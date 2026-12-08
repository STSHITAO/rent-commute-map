"""Build complete rental cohorts from local CSV or JSONL observations."""

import argparse
import csv
import hashlib
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Iterable, Mapping

import h3
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.app.db.rent_store import (
    DEFAULT_DB, City, DataTier, RoomType, RentStore, SnapshotData,
)
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.services.geo import CoordType, distance_km, to_wgs84

ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = ROOT / "data" / "raw" / "rent"
METRO_DIR = ROOT / "data" / "processed"
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
ROOM_ALIASES = {"一居": "1br", "两居": "2br", "二居": "2br", "三居": "3br"}


class RentObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    city: City
    community_name: str = Field(min_length=1)
    district: str
    subdistrict: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    coord_type: CoordType
    room_type: RoomType
    monthly_rent: float = Field(ge=500, le=50000)
    source: str = Field(min_length=1)
    snapshot_month: Annotated[str, Field(pattern=MONTH_PATTERN)]
    data_tier: DataTier | None = None

    @property
    def tier(self) -> DataTier:
        if self.data_tier:
            return self.data_tier
        return {
            "benchmark_seed": "benchmark_seed", "lianjia": "scraped", "scraped": "scraped",
        }.get(self.source.casefold(), "open_dataset")

    @property
    def identity(self) -> str:
        normalized = [_key(text) for text in (self.city, self.district, self.subdistrict, self.community_name)]
        # Seeds cannot change the geometry of an independently observed community.
        if self.tier == "benchmark_seed":
            normalized.append(self.tier)
        return _identifier(self.city, normalized)

    @classmethod
    def parse_record(cls, record: Mapping) -> "RentObservation":
        values = dict(record)
        if "location" in values or "provenance" in values:
            location = values.pop("location")
            provenance = values.pop("provenance")
            if (
                not isinstance(location, dict) or not isinstance(provenance, dict)
                or values.keys() & (location.keys() | provenance.keys())
                or location.keys() & provenance.keys()
            ):
                raise ValueError("Invalid collector envelope")
            values.update(location)
            values.update(provenance)
        room_type = str(values.get("room_type", "")).strip().lower()
        values["room_type"] = ROOM_ALIASES.get(room_type, room_type)
        observation = cls.model_validate(values)
        lng, lat = to_wgs84(observation.lng, observation.lat, observation.coord_type)
        if not (-180 <= lng <= 180 and -90 <= lat <= 90):
            raise ValueError("Converted WGS-84 coordinates are out of range.")
        return observation.model_copy(update={"lng": lng, "lat": lat, "coord_type": "wgs84"})


def _key(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _identifier(prefix: str, values: Iterable) -> str:
    data = json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(data.encode()).hexdigest()[:24]}"


def read_records(paths: Iterable[Path]):
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as source:
            if path.suffix.lower() == ".csv":
                yield from csv.DictReader(source)
            elif path.suffix.lower() == ".jsonl":
                for number, line in enumerate(source, 1):
                    if not line.strip():
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError as error:
                        raise ValueError(f"{path}:{number}: {error.msg}") from error
            else:
                raise ValueError(f"Expected CSV or JSONL: {path}")


def _keep_iqr(rows: list[RentObservation]) -> list[RentObservation]:
    if len(rows) < 4:
        return rows
    p25, p75 = np.percentile([row.monthly_rent for row in rows], [25, 75])
    fence = 1.5 * (p75 - p25)
    return [row for row in rows if p25 - fence <= row.monthly_rent <= p75 + fence]


def _rent_stats(rents, month, room, tier, updated_at, *, weights=None):
    if weights is None:
        p25, median, p75 = np.percentile(rents, [25, 50, 75])
    else:
        sorted_indices = np.argsort(rents, kind="stable")
        sorted_rents = np.asarray(rents)[sorted_indices]
        cumulative = np.cumsum(np.asarray(weights)[sorted_indices])
        p25, median, p75 = sorted_rents[np.searchsorted(cumulative, cumulative[-1] * np.array([0.25, 0.5, 0.75]))]
    return {
        "snapshot_month": month, "room_type": room, "data_tier": tier,
        "rent_median": round(float(median), 2), "rent_p25": round(float(p25), 2),
        "rent_p75": round(float(p75), 2), "sample_count": len(rents), "updated_at": updated_at,
    }


def _station_index(network: MetroNetwork, index: int) -> dict:
    lng, lat = map(float, network.coordinates[index])
    name = network.names[index]
    return {
        "station_id": _identifier(network.city, (name, lng, lat)),
        "station_name": name, "lat": lat, "lng": lng,
    }


def _rollup(groups, *, city, month, room, tier, updated_at, smooth, station=False):
    prepared = {}
    for key, entries in sorted(groups.items()):
        locations, rents = zip(*entries, strict=True)
        samples = [rent for group in rents for rent in group]
        if station:
            meta = key
            prepared[meta[0]] = ({
                "city": city, "station_id": meta[0], "station_name": meta[1],
                "lat": meta[2], "lng": meta[3], "community_count": len(entries),
            }, samples)
        else:
            lat, lng = h3.cell_to_latlng(key)
            district = Counter(row["district"] for row in locations).most_common(1)[0][0]
            prepared[key] = ({
                "city": city, "h3_cell": key, "center_lat": lat, "center_lng": lng,
                "district": district, "community_count": len(entries), "is_smoothed": 0,
            }, samples)

    for key, (metadata, samples) in prepared.items():
        statistics = _rent_stats(samples, month, room, tier, updated_at)
        if not station and smooth and len(samples) < 3:
            nearby = set(h3.grid_disk(key, 1)) - {key}
            donors = [
                (cell, data, rents) for cell, (data, rents) in prepared.items()
                if cell != key and len(rents) >= 3 and (
                    cell in nearby or (metadata["district"] and data["district"] == metadata["district"])
                )
            ]
            if donors:
                combined = list(samples)
                weights = [1.0] * len(samples)
                point = (metadata["center_lng"], metadata["center_lat"])
                for _, data, rents in donors:
                    distance = distance_km(point, (data["center_lng"], data["center_lat"]))
                    combined.extend(rents)
                    weights.extend([1 / (1 + float(distance))] * len(rents))
                statistics.update({
                    field: value for field, value in _rent_stats(
                        combined, month, room, tier, updated_at, weights=weights,
                    ).items() if field.startswith("rent_")
                })
                metadata["is_smoothed"] = 1
        yield {**metadata, **statistics}


def ingest_records(
    records: Iterable[Mapping], store: RentStore, metro_dir: Path = METRO_DIR,
    *, smooth: bool = True,
) -> dict[str, int]:
    """Normalize observations and replace all represented city/month/tier cohorts."""
    grouped = defaultdict(list)
    rejected = 0
    for record in records:
        try:
            row = RentObservation.parse_record(record)
        except (TypeError, ValueError, KeyError, ValidationError):
            rejected += 1
            continue
        grouped[row.city, row.snapshot_month, row.tier, row.identity, row.room_type].append(row)

    cleaned = {key: _keep_iqr(rows) for key, rows in grouped.items()}
    retained = sum(map(len, cleaned.values()))
    rejected += sum(map(len, grouped.values())) - retained
    if not retained:
        return {"sample_count": 0, "rejected": rejected, "snapshots": 0}
    cities = {key[0] for key in cleaned}
    networks = {city: MetroNetwork.load(metro_dir / f"metro_{city}.json") for city in sorted(cities)}
    existing = store.locations(cities)

    all_locations = defaultdict(list)
    for (_, _, _, identity, _), rows in sorted(cleaned.items()):
        all_locations[identity].extend(rows)
    locations = {}
    station_meta = {}
    for identity, rows in all_locations.items():
        row = min(rows, key=lambda sample: (sample.community_name, sample.district, sample.subdistrict))
        network = networks[row.city]
        if identity in existing:
            location = existing[identity]
            lng, lat = location["lng"], location["lat"]
        else:
            lng, lat = map(float, np.median([(item.lng, item.lat) for item in rows], axis=0))
        indices, walk = network.nearest_stations((lng, lat))
        station = _station_index(network, indices[0])
        location = existing.get(identity) or {
            "community_id": identity, "city": row.city, "name": row.community_name,
            "district": row.district, "subdistrict": row.subdistrict,
            "lat": lat, "lng": lng,
            "h3_res8": h3.latlng_to_cell(lat, lng, 8), "h3_res9": h3.latlng_to_cell(lat, lng, 9),
            "nearest_station_id": station["station_id"], "nearest_station_name": station["station_name"],
            "metro_walk_min": float(walk[0]),
        }
        if station["station_id"] != location["nearest_station_id"]:
            raise ValueError(f"Metro station data changed for {identity}; rebuild the rental database.")
        locations[identity] = location
        station_meta[identity] = tuple(station.values())

    updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rent_rows, grids, stations = [], [], []
    cohorts = defaultdict(list)
    for (city, month, tier, identity, room), rows in sorted(cleaned.items()):
        rents = [row.monthly_rent for row in rows]
        rent_rows.append({"community_id": identity, **_rent_stats(rents, month, room, tier, updated_at)})
        cohorts[city, month, tier, room].append((identity, rents))

    for (city, month, tier, room), entries in sorted(cohorts.items()):
        by_grid, by_station = defaultdict(list), defaultdict(list)
        for identity, rents in entries:
            location = locations[identity]
            by_grid[location["h3_res8"]].append((location, rents))
            by_station[station_meta[identity]].append((location, rents))
        options = dict(city=city, month=month, room=room, tier=tier, updated_at=updated_at)
        grids.extend(_rollup(by_grid, smooth=smooth, **options))
        stations.extend(_rollup(by_station, station=True, smooth=False, **options))
    store.replace_snapshots(
        {(city, month, tier) for city, month, tier, _ in cohorts},
        SnapshotData(list(locations.values()), rent_rows, grids, stations),
    )
    return {"sample_count": retained, "rejected": rejected, "snapshots": len(rent_rows)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="*", type=Path, help="Complete CSV/JSONL cohorts")
    parser.add_argument("--input-dir", type=Path, default=RAW_DIR)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--metro-dir", type=Path, default=METRO_DIR)
    parser.add_argument("--no-smoothing", action="store_true")
    args = parser.parse_args()
    files = args.inputs or sorted({*args.input_dir.glob("*.jsonl"), *args.input_dir.glob("*.csv")})
    if not files:
        parser.error("No input CSV or JSONL files found")
    stats = ingest_records(read_records(files), RentStore(args.db), args.metro_dir, smooth=not args.no_smoothing)
    print(json.dumps(stats, ensure_ascii=False), file=sys.stdout)
    return 0 if stats["sample_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
