"""Read-only handoff to WP1/WP4's immutable release bundle."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Protocol

import h3
from zoneinfo import ZoneInfo

from ..config.city_config import CityConfig, Layout
from ..engine.fare_provider import FareMatrix, MatrixFareProvider
from ..engine.metro_provider import MetroNetwork, ResidentialAccessIndex
from ..engine.optimizer import CandidateCommunity
from ..schemas.optimize import Coverage, Freshness, PriceType, RentalType
from ..services.geo import Point
from .rent_contract import parse_instant
from .release_files import checksum, release_id_valid, safe_artifact
from .release_schema import open_readonly, verify_aggregate_schema


class ReleaseUnavailable(RuntimeError):
    """A release could not be read or validated."""


class ReleaseNotFound(LookupError):
    """An explicitly requested release is no longer retained."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RentUnit:
    city: str
    layout: Layout
    rental_type: RentalType
    price_type: PriceType
    rent_version: str
    observed_from: date
    observed_to: date
    published_at: datetime
    approved_source_ids: frozenset[str]
    accepted: bool
    coverage: Coverage
    independent_sample_count: int | None = None
    coordinate_match_rate: float | None = None
    holdout_count: int | None = None
    rent_mdape: float | None = None
    coverage_metro_version: str | None = None

    def freshness(self, today: date) -> Freshness:
        age = (today - self.observed_to).days
        if age < 0:
            raise ReleaseUnavailable("Future observation date in the active unit")
        if age > 120:
            return "stale"
        return "warning" if age > 90 else "current"


@dataclass(frozen=True, slots=True)
class TrafficVersions:
    metro: str | None = None
    fare: str | None = None
    access: str | None = None
    places: str | None = None


class ReleaseSnapshot(Protocol):
    release_id: str
    algorithm_version: str
    units: tuple[RentUnit, ...]

    def metro_network(self, city: str) -> MetroNetwork | None: ...
    def fare_provider(self, city: str) -> MatrixFareProvider | None: ...
    def access_index(self, city: str) -> ResidentialAccessIndex | None: ...
    def places(self, city: str) -> tuple[dict, ...]: ...
    def community_point(self, city: str, community_id: str) -> Point | None: ...
    def community_detail(self, unit: RentUnit, community_id: str) -> dict | None: ...
    def traffic_versions(self, city: str) -> TrafficVersions: ...
    def candidates(self, unit: RentUnit) -> tuple[CandidateCommunity, ...]: ...
    def heatmap(self, unit: RentUnit) -> tuple[list[dict], list[dict]]: ...


class ReleaseSource(Protocol):
    def pin(self, release_id: str | None = None) -> ReleaseSnapshot | None: ...


def local_today(city: CityConfig) -> date:
    return datetime.now(ZoneInfo(city.timezone)).date()


Clock = Callable[[CityConfig], date]





class LocalReleaseSource:
    def __init__(self, root: Path, *, releases_dir: Path | None = None):
        self.root = root
        self.releases_dir = releases_dir if releases_dir is not None else root / "releases"
        self.lock = Lock()
        self.current: tuple[tuple[str, str], _LocalSnapshot] | None = None

    def pin(self, release_id: str | None = None) -> ReleaseSnapshot | None:
        pointer = self.root / "active_manifest.json"
        try:
            with self.lock:
                try:
                    active = json.loads(pointer.read_bytes())
                except FileNotFoundError:
                    active = None
                if release_id is not None and not release_id_valid(release_id):
                    raise ReleaseNotFound
                if release_id is not None and (active is None or release_id != active["release_id"]):
                    directory = safe_artifact(self.releases_dir, release_id)
                    try:
                        raw = safe_artifact(directory, "release_manifest.json").read_bytes()
                    except FileNotFoundError as error:
                        raise ReleaseNotFound from error
                    return self._load_pinned(release_id, directory, raw)
                if active is None:
                    return None
                release_id, digest = active["release_id"], active["manifest_sha256"]
                if not release_id_valid(release_id):
                    raise ValueError("Invalid active release identifier")
                identity = release_id, digest
                if self.current is None or self.current[0] != identity:
                    directory = safe_artifact(self.releases_dir, release_id)
                    raw = safe_artifact(directory, "release_manifest.json").read_bytes()
                    if hashlib.sha256(raw).hexdigest() != digest:
                        raise ValueError("Active release manifest checksum mismatch")
                    self.current = identity, self._load_pinned(release_id, directory, raw)
                return self.current[1]
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
            raise ReleaseUnavailable("Unable to open the active release") from error


    def _load_pinned(self, release_id, directory, raw):
        manifest = json.loads(raw)
        # On the publisher host, check the receipt independently of the active pointer.
        receipts = self.root / ".release-receipts"
        if "assembled_at" in manifest and receipts.is_dir():
            file = safe_artifact(receipts, release_id + ".json")
            expected = {"release_id": release_id, "manifest_sha256": hashlib.sha256(raw).hexdigest()}
            if json.loads(file.read_bytes()) != expected:
                raise ValueError("Invalid publication receipt")
        snapshot = _LocalSnapshot(directory, release_id, manifest)
        snapshot.manifest_sha256 = hashlib.sha256(raw).hexdigest()
        return snapshot


class _LocalSnapshot:
    def __init__(self, directory: Path, release_id: str, data: dict):
        if data["schema_version"] != 1 or data["release_id"] != release_id:
            raise ValueError("Unexpected release schema or ID")
        self.release_id = release_id
        self.algorithm_version = data["algorithm_version"]
        self.directory = directory
        self.artifacts = data["artifacts"]
        self.traffic = data["traffic"]
        self.db_path = self._verified_file("rent_map.db")
        self.units = tuple(_read_unit(row) for row in data["rent_units"])
        keys = {(unit.city, unit.layout, unit.rental_type, unit.price_type) for unit in self.units}
        if len(keys) != len(self.units):
            raise ValueError("Duplicate rent unit in the release")
        self.networks = {}
        self.fare_providers = {}
        self.places_by_city = {}
        self.access_by_city = {}
        for city, record in self.traffic.items():
            network = MetroNetwork.load(self._verified_file(record["metro_path"]))
            if network.city != city or (network.version and network.version != record["metro_version"]):
                raise ValueError("Metro artifact and release city or version mismatch")
            self.networks[city] = network
            if record.get("fare_path"):
                matrix = FareMatrix.load(
                    self._verified_file(record["fare_path"]), city, [row.station_id for row in network.stations],
                )
                if matrix.version != record["fare_version"]:
                    raise ValueError("Fare version does not match the release")
                self.fare_providers[city] = MatrixFareProvider(matrix)
            if record.get("places_path"):
                self.places_by_city[city] = self._load_places(city, record)
            if record.get("access_path"):
                self.access_by_city[city] = self._load_access(city, record, network)
        with closing(self._connect()) as db:
            verify_aggregate_schema(db)

    def _verified_file(self, name: str) -> Path:
        path = safe_artifact(self.directory, name)
        evidence = self.artifacts[name]
        if path.stat().st_size != evidence["size_bytes"] or checksum(path) != evidence["sha256"]:
            raise ValueError("Invalid release artifact checksum or size")
        return path

    def _connect(self) -> sqlite3.Connection:
        return open_readonly(self.db_path)

    def metro_network(self, city: str) -> MetroNetwork | None:
        return self.networks.get(city)

    def traffic_versions(self, city: str) -> TrafficVersions:
        row = self.traffic.get(city, {})
        return TrafficVersions(
            row.get("metro_version"), row.get("fare_version"), row.get("access_version"), row.get("places_version"),
        )

    def fare_provider(self, city):
        return self.fare_providers.get(city)

    def access_index(self, city):
        return self.access_by_city.get(city)

    def places(self, city):
        return self.places_by_city.get(city, ())

    def _load_places(self, city, record):
        data = json.loads(self._verified_file(record["places_path"]).read_bytes())
        if data["schema_version"] != 1 or data["city"] != city or data["version"] != record["places_version"]:
            raise ValueError("Places artifact version or city mismatch")
        items = []
        unique = set()
        for item in data["items"]:
            key = item["place_id"]
            if (
                not key or key in unique or not isinstance(item["name"], str) or not item["name"]
                or not isinstance(item["aliases"], list) or any(not isinstance(alias, str) for alias in item["aliases"])
                or not isinstance(item["type"], str) or not item["type"].strip()
                or (item["district"] is not None and not isinstance(item["district"], str))
            ):
                raise ValueError("Invalid public place")
            unique.add(key)
            items.append({
                "place_id": key, "name": item["name"], "aliases": item["aliases"],
                "district": item["district"], "type": item["type"], "point": Point(**item["point"]),
            })
        return tuple(items)

    def _load_access(self, city, record, network):
        data = json.loads(self._verified_file(record["access_path"]).read_bytes())
        if (
            data["schema_version"] != 1 or data["city"] != city
            or data["access_version"] != record["access_version"]
            or data["metro_version"] != record["metro_version"]
            or not data["walk_model_version"] or not data["catalog_version"]
            or data["index_max_minutes"] != 25
        ):
            raise ValueError("Residential access artifact city, version or coverage mismatch")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT community_id, lat, lng, catalog_version FROM communities WHERE city=?", (city,),
            )
            return ResidentialAccessIndex(data, network, rows)

    def community_point(self, city, community_id):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT lat, lng FROM communities WHERE city=? AND community_id=?", (city, community_id),
            ).fetchone()
        return Point(lat=row["lat"], lng=row["lng"]) if row else None

    def community_detail(self, unit, community_id):
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT c.community_id, c.name, c.district, c.subdistrict, c.lat, c.lng, c.h3_res8,
                          r.rent_median, r.rent_p25, r.rent_p75, r.independent_sample_count,
                          r.observed_from, r.observed_to, r.approved_source_ids_json, r.confidence,
                          r.area_p25, r.area_p75
                   FROM community_rent_snapshots AS r JOIN communities AS c USING (city, community_id)
                   WHERE r.city=? AND r.layout=? AND r.rental_type=? AND r.price_type=?
                         AND r.rent_version=? AND r.community_id=? AND r.independent_sample_count>=3""",
                (*self._key(unit), community_id),
            ).fetchone()
        if row is None:
            return None
        candidate = _read_candidate(row, unit)
        data = dict(row)
        data["approved_source_ids"] = sorted(_approved_sources(json.loads(data.pop("approved_source_ids_json"))))
        data.pop("lat")
        data.pop("lng")
        return {**data, "point": candidate.point}

    @staticmethod
    def _key(unit: RentUnit):
        return unit.city, unit.layout, unit.rental_type, unit.price_type, unit.rent_version

    def candidates(self, unit: RentUnit) -> tuple[CandidateCommunity, ...]:
        try:
            with closing(self._connect()) as db:
                rows = db.execute(
                    """SELECT c.community_id, c.name, c.district, c.lat, c.lng, c.h3_res8,
                              r.rent_median, r.rent_p25, r.rent_p75, r.independent_sample_count,
                              r.observed_from, r.observed_to, r.approved_source_ids_json
                       FROM community_rent_snapshots AS r JOIN communities AS c USING (city, community_id)
                       WHERE r.city=? AND r.layout=? AND r.rental_type=? AND r.price_type=?
                             AND r.rent_version=? AND r.confidence='qualified' AND r.independent_sample_count>=6
                       ORDER BY c.community_id""",
                    self._key(unit),
                )
                candidates = tuple(_read_candidate(row, unit) for row in rows)
                if len(candidates) != unit.coverage.qualified_communities:
                    raise ValueError("Dataset coverage and candidate count do not agree")
                return candidates
        except (sqlite3.Error, ValueError, TypeError, KeyError) as error:
            raise ReleaseUnavailable("Unable to open the qualified rent cohort") from error

    def heatmap(self, unit: RentUnit) -> tuple[list[dict], list[dict]]:
        filters = "WHERE city=? AND layout=? AND rental_type=? AND price_type=? AND rent_version=?"
        with closing(self._connect()) as db:
            grids = db.execute(f"SELECT * FROM coarse_grid_snapshots {filters} ORDER BY h3_cell", self._key(unit))
            stations = db.execute(
                f"SELECT * FROM coarse_station_snapshots {filters} AND metro_version=? ORDER BY station_id",
                (*self._key(unit), self.traffic_versions(unit.city).metro),
            )
            return [dict(row) for row in grids], [dict(row) for row in stations]


def _read_unit(row: dict) -> RentUnit:
    quality = row["quality"]
    observed_from = date.fromisoformat(row["observed_from"])
    observed_to = date.fromisoformat(row["observed_to"])
    published_at = parse_instant(row["published_at"])
    sources = _approved_sources(row["approved_source_ids"])
    if observed_from > observed_to or published_at.utcoffset() is None:
        raise ValueError("Invalid dates or sources in rent release unit")
    return RentUnit(
        city=row["city"], layout=row["layout"], rental_type=row["rental_type"], price_type=row["price_type"],
        rent_version=row["rent_version"], observed_from=observed_from, observed_to=observed_to,
        published_at=published_at, approved_source_ids=sources, accepted=quality["accepted"] is True,
        coverage=Coverage(**{name: quality[name] for name in Coverage.model_fields}),
        independent_sample_count=quality.get("independent_sample_count"),
        coordinate_match_rate=quality.get("coordinate_match_rate"),
        holdout_count=quality.get("holdout_count"), rent_mdape=quality.get("rent_mdape"),
        coverage_metro_version=row.get("coverage_metro_version"),
    )


def _approved_sources(values: list[str]) -> frozenset[str]:
    if not isinstance(values, list) or not values or any(
        not isinstance(value, str) or not value.strip() or value == "benchmark_seed" for value in values
    ):
        raise ValueError("Expected an approved source list without benchmark data")
    return frozenset(values)


def _read_candidate(row: sqlite3.Row, unit: RentUnit) -> CandidateCommunity:
    observed_from = date.fromisoformat(row["observed_from"])
    observed_to = date.fromisoformat(row["observed_to"])
    sources = _approved_sources(json.loads(row["approved_source_ids_json"]))
    if not sources or not sources <= unit.approved_source_ids:
        raise ValueError("Invalid source in rent release")
    if not unit.observed_from <= observed_from <= observed_to <= unit.observed_to:
        raise ValueError("Candidate observations are outside the rent unit")
    point = Point(lat=row["lat"], lng=row["lng"])
    if h3.latlng_to_cell(point.lat, point.lng, 8) != row["h3_res8"]:
        raise ValueError("Stored H3 cell does not match the community point")
    return CandidateCommunity(
        id=row["community_id"], name=row["name"], district=row["district"],
        point=point, rent=row["rent_median"], h3_cell=row["h3_res8"],
        rent_p25=row["rent_p25"], rent_p75=row["rent_p75"],
        independent_sample_count=row["independent_sample_count"], observed_from=observed_from, observed_to=observed_to,
    )
