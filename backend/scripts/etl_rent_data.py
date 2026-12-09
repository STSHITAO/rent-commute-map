"""Import WP1 observations locally or explicitly build legacy demo cohorts."""

import argparse
import csv
import hashlib
import io
import json
import sqlite3
from contextlib import closing
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Iterable, Mapping

import h3
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.db.rent_store import (
    DEFAULT_DB, City, DataTier, RoomType, RentStore, SnapshotData,
)
from backend.app.db.raw_store import DEFAULT_RAW_DB, RawObservationStore
from backend.app.db.release_files import atomic_json
from backend.app.db.rent_contract import CollectionBatch
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.services.geo import CoordType, Coordinates, Point, distance_km, to_wgs84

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
        point = to_wgs84(Coordinates(lat=observation.lat, lng=observation.lng), observation.coord_type)
        return observation.model_copy(update={"lng": point.lng, "lat": point.lat, "coord_type": "wgs84"})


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
    station = network.stations[index]
    return {
        "station_id": station.station_id, "station_name": station.name,
        "lat": station.point.lat, "lng": station.point.lng,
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
                point = Point(lat=metadata["center_lat"], lng=metadata["center_lng"])
                for _, data, rents in donors:
                    distance = distance_km(point, Point(lat=data["center_lat"], lng=data["center_lng"]))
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
    """Build legacy demo cohorts. This data never enters the release publisher."""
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
    configs = CityConfigRegistry.load()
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
            point = Point(lat=location["lat"], lng=location["lng"])
        else:
            point = Point(lat=np.median([item.lat for item in rows]), lng=np.median([item.lng for item in rows]))
        station_index, distance = network.nearest_station(point)
        walk = configs[row.city].access
        station = _station_index(network, station_index)
        location = existing.get(identity) or {
            "community_id": identity, "city": row.city, "name": row.community_name,
            "district": row.district, "subdistrict": row.subdistrict,
            "lat": point.lat, "lng": point.lng,
            "h3_res8": h3.latlng_to_cell(point.lat, point.lng, 8),
            "h3_res9": h3.latlng_to_cell(point.lat, point.lng, 9),
            "nearest_station_id": station["station_id"], "nearest_station_name": station["station_name"],
            "metro_walk_min": distance * (walk.detour_factor * 60 / walk.walk_speed_kmh),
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


def _rows_from_bytes(data, suffix):
    text = data.decode("utf-8-sig")
    if suffix == ".csv":
        yield from csv.DictReader(io.StringIO(text, newline=""))
    elif suffix == ".jsonl":
        for line in text.splitlines():
            if line.strip():
                yield json.loads(line)
    else:
        raise ValueError("Expected CSV or JSONL")


def export_transport_catalog(path: Path, config, catalog_version: str) -> dict:
    if not catalog_version.strip():
        raise ValueError("Catalog version is required")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT community_id, lat, lng FROM community_catalog
               WHERE city=? AND catalog_version=? AND verification_status='verified'
               ORDER BY community_id""",
            (config.city_id, catalog_version),
        )
        items = []
        for row in rows:
            point = Point(lat=row["lat"], lng=row["lng"])
            if not config.contains_point(point):
                raise ValueError("Verified catalog contains a point outside the configured service area")
            items.append({"community_id": row["community_id"], "point": {"lat": point.lat, "lng": point.lng}})
    if not items:
        raise ValueError("No verified communities found for the requested city and catalog version")
    return {"city": config.city_id, "catalog_version": catalog_version, "communities": items}


def _local_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-db", type=Path, default=DEFAULT_RAW_DB)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_REGISTRY)
    commands = parser.add_subparsers(dest="mode", required=True)
    catalog = commands.add_parser("import-catalog")
    catalog.add_argument("--city", required=True)
    catalog.add_argument("--input", type=Path, required=True, help="JSON array of reviewed catalog entries")
    transport = commands.add_parser("export-transport-catalog")
    transport.add_argument("--city", required=True)
    transport.add_argument("--catalog-version", required=True)
    transport.add_argument("--output", type=Path, required=True)
    batch = commands.add_parser("import-batch")
    batch.add_argument("--batch", type=Path, required=True, help="Reviewed batch metadata JSON")
    batch.add_argument("--input", type=Path, required=True, help="Local CSV or JSONL observations")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--unmatched-id", required=True)
    resolve.add_argument("--community-id", required=True)
    resolve.add_argument("--corrections", type=Path)
    demo = commands.add_parser("legacy-demo")
    demo.add_argument("inputs", nargs="*", type=Path, help="Complete demo CSV/JSONL cohorts")
    demo.add_argument("--input-dir", type=Path, default=RAW_DIR)
    demo.add_argument("--db", type=Path, default=DEFAULT_DB)
    demo.add_argument("--metro-dir", type=Path, default=METRO_DIR)
    demo.add_argument("--no-smoothing", action="store_true")
    args = parser.parse_args()
    if args.mode != "legacy-demo":
        try:
            configs = CityConfigRegistry.load(args.config_dir)
            if args.mode == "export-transport-catalog":
                if args.output.resolve() == args.raw_db.resolve():
                    raise ValueError("The export must not overwrite the raw database")
                result = export_transport_catalog(args.raw_db, configs[args.city], args.catalog_version)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(args.output, result)
                print(json.dumps({"exported": len(result["communities"]), "catalog_version": args.catalog_version}))
                return 0
            store = RawObservationStore(args.raw_db, configs, SourceRegistry.load(args.sources))
            if args.mode == "import-catalog":
                result = {"catalog_entries": store.import_catalog(args.city, _local_json(args.input))}
            elif args.mode == "import-batch":
                spec = CollectionBatch.model_validate(_local_json(args.batch))
                result = store.import_batch(spec, args.input.read_bytes(), lambda data: _rows_from_bytes(data, args.input.suffix.lower()))
            else:
                corrections = _local_json(args.corrections) if args.corrections else None
                store.resolve(args.unmatched_id, args.community_id, corrections=corrections)
                result = {"status": "matched"}
        except (ValueError, KeyError, OSError, sqlite3.Error) as error:
            # Pydantic errors include raw input by default. CLI diagnostics keep that payload local.
            if isinstance(error, ValidationError):
                parser.error("; ".join(f"{item['loc']}: {item['type']}" for item in error.errors(include_input=False)))
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    files = args.inputs or sorted({*args.input_dir.glob("*.jsonl"), *args.input_dir.glob("*.csv")})
    if not files:
        parser.error("No input CSV or JSONL files found")
    stats = ingest_records(read_records(files), RentStore(args.db), args.metro_dir, smooth=not args.no_smoothing)
    print(json.dumps(stats, ensure_ascii=False), file=sys.stdout)
    return 0 if stats["sample_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
