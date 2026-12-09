"""Fail-closed validation for production aggregate releases."""

import json
from collections import Counter
from contextlib import closing
from math import isfinite

import h3
from pydantic import TypeAdapter

from ..services.geo import Point
from .quality_gate import grade_quality
from .release_files import file_descriptor, release_id_valid, safe_artifact
from .release_reader import _LocalSnapshot
from .release_schema import open_readonly, verify_database_integrity
from .rent_contract import Identifier, Scope, SamplingWindow, local_day, parse_day, parse_instant


KINDS = ("metro", "fare", "access", "places")
_REVIEW_ID = TypeAdapter(Identifier)
TRAFFIC_FIELDS = {f"{kind}_{field}" for kind in KINDS for field in ("version", "path")}
UNIT_FIELDS = {
    "city", "layout", "rental_type", "price_type", "rent_version", "window_from", "window_to",
    "observed_from", "observed_to", "published_at", "approved_source_ids", "quality",
    "evidence_path", "coverage_metro_version",
}


def _read_json(path):
    return json.loads(path.read_bytes())


def _fields(row, required, optional=()):
    if not isinstance(row, dict) or set(row) - set(required) - set(optional) or not set(required) <= set(row):
        raise ValueError("RELEASE_PAYLOAD_HAS_UNEXPECTED_FIELDS")


def _sources(ids, registry, today, purpose="production_aggregation"):
    if not isinstance(ids, list) or any(not isinstance(key, str) for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("INVALID_SOURCE_LIST")
    if "benchmark_seed" in ids:
        raise ValueError("BENCHMARK_SEED_NOT_PUBLISHABLE")
    for source_id in ids:
        registry.require(source_id, purpose, today)
    return set(ids)


def _unit_identity(row):
    return tuple(row[key] for key in ("city", "layout", "rental_type", "price_type", "rent_version"))


def _transport_shapes(kind, path):
    data = _read_json(path)
    if kind == "places":
        _fields(data, ("schema_version", "city", "version", "items"))
        for item in data["items"]:
            _fields(item, ("place_id", "name", "aliases", "district", "type", "point"))
            _fields(item["point"], ("lat", "lng"))
    elif kind == "access":
        _fields(data, ("schema_version", "city", "access_version", "metro_version", "catalog_version",
                       "walk_model_version", "index_max_minutes", "homes"), ("version", "walk_model_parameters"))
        if "walk_model_parameters" in data:
            _fields(data["walk_model_parameters"], ("walk_speed_kmh", "detour_factor"))
        for links in data["homes"].values():
            for link in links:
                _fields(link, ("station_id", "walk_minutes", "estimate_status"), ("evidence_id",))
    elif kind == "fare":
        _fields(data, ("schema_version", "city", "fare_version", "compatible_station_ids_hash", "policies", "fares"))
    else:
        _fields(data, ("schema_version", "city", "version", "coord_type", "stations", "states", "edges",
                       "state_ids", "time_matrix", "predecessor_edge", "stats"),
                ("intermediate_predecessor_edge", "lines", "sources"))
        if data["schema_version"] != 2:
            raise ValueError("PRODUCTION_REQUIRES_VERSIONED_STATE_GRAPH")
        _fields(data["stats"], ("line_count", "station_count", "component_count",
                                 "component_sizes", "largest_component_share"))
        for station in data["stations"]:
            _fields(station, ("station_id", "name", "point", "operating"))
            _fields(station["point"], ("lat", "lng"))


def _verify_units(directory, document, cities, registry, now):
    unit_rows = {}
    allowed_sources = {}
    required_artifacts = {"rent_map.db"}
    for unit in document["rent_units"]:
        _fields(unit, UNIT_FIELDS)
        scope = Scope.model_validate({name: unit[name] for name in Scope.model_fields})
        config = cities[unit["city"]]
        today = local_day(now, config)
        published = parse_instant(unit["published_at"])
        if published > now:
            raise ValueError("RENT_PUBLICATION_IN_FUTURE")
        publication_day = local_day(published, config)
        window = SamplingWindow(window_from=unit["window_from"], window_to=unit["window_to"])
        window.check_publish_date(publication_day)
        from_day, to_day = parse_day(unit["observed_from"]), parse_day(unit["observed_to"])
        key = _unit_identity(unit)
        if not (window.window_from <= from_day <= to_day <= window.window_to):
            raise ValueError("OBSERVATION_DATES_OUTSIDE_APPROVED_WINDOW")
        scope_key = key[:-1]
        if scope_key in unit_rows:
            raise ValueError("DUPLICATE_RENT_PUBLICATION_UNIT")
        unit_rows[scope_key] = unit
        sources = _sources(unit["approved_source_ids"], registry, today)
        if not sources:
            raise ValueError("APPROVED_SOURCE_REQUIRED")
        allowed_sources[key] = sources
        report = _read_json(safe_artifact(directory, unit["evidence_path"]))
        report_fields = {
            "schema_version", "city", "layout", "rental_type", "price_type", "rent_version", "review_id",
            "window_from", "window_to", "observed_from", "observed_to", "covered_districts",
            "coverage_metro_version", "approved_source_ids", "validation_source_ids", "quality",
        }
        _fields(report, report_fields)
        _REVIEW_ID.validate_python(report["review_id"], strict=True)
        if (
            report["schema_version"] != 1
            or any(report[field] != unit[field] for field in (report_fields & UNIT_FIELDS))
            or not _sources(report["validation_source_ids"], registry, today, "validation")
        ):
            raise ValueError("RENT_EVIDENCE_MISMATCH")
        kwargs = {name: value for name, value in unit["quality"].items() if name not in {"accepted", "blockers"}}
        computed = grade_quality(config, scope, complete_districts=report["covered_districts"], **kwargs)
        if (unit["quality"]["accepted"] is not True or not computed.accepted
                or unit["quality"]["blockers"] != []):
            raise ValueError("RENT_QUALITY_GATE_FAILED")
        required_artifacts.add(unit["evidence_path"])
    return {_unit_identity(unit): unit for unit in unit_rows.values()}, allowed_sources, required_artifacts


def _rent_amounts(row):
    values = [row[key] for key in ("rent_p25", "rent_median", "rent_p75")]
    if not all(type(value) in (float, int) and isfinite(value) and value > 0 for value in values):
        raise ValueError("INVALID_RENT_PERCENTILES")
    if values != sorted(values):
        raise ValueError("INVALID_RENT_PERCENTILES")


def _verify_aggregates(db, units, allowed_sources, cities, registry, now, snapshot):
    counts, grid_sizes, stations, covered = Counter(), Counter(), Counter(), Counter()
    used_communities = set()
    for row in db.execute("SELECT * FROM community_rent_snapshots"):
        key = _unit_identity(row)
        unit = units.get(key)
        if not unit or not unit["observed_from"] <= row["observed_from"] <= row["observed_to"] <= unit["observed_to"]:
            raise ValueError("COMMUNITY_SNAPSHOT_NOT_ALIGNED_WITH_MANIFEST")
        parse_day(row["observed_from"])
        parse_day(row["observed_to"])
        config = cities[row["city"]]
        source_ids = _sources(json.loads(row["approved_source_ids_json"]), registry, local_day(now, config))
        if not source_ids or not source_ids <= allowed_sources[key]:
            raise ValueError("COMMUNITY_SOURCE_NOT_IN_UNIT")
        if row["independent_sample_count"] < 3 or (
            row["confidence"] == "qualified" and row["independent_sample_count"] < 6
        ):
            raise ValueError("COMMUNITY_SNAPSHOT_HAS_TOO_FEW_SAMPLES")
        for value in (row["area_p25"], row["area_p75"]):
            if value is not None and not isfinite(value):
                raise ValueError("INVALID_AREA_PERCENTILES")
        _rent_amounts(row)
        counts[key] += row["confidence"] == "qualified"
        used_communities.add((row["city"], row["community_id"]))
    for row in db.execute("SELECT * FROM communities"):
        point = Point(lat=row["lat"], lng=row["lng"])
        if (
            (row["city"], row["community_id"]) not in used_communities
            or not cities[row["city"]].contains_point(point)
            or h3.latlng_to_cell(point.lat, point.lng, 8) != row["h3_res8"]
            or h3.latlng_to_cell(point.lat, point.lng, 9) != row["h3_res9"]
        ):
            raise ValueError("INVALID_PUBLIC_COMMUNITY")
    current_stations = {
        city: {station.station_id for station in network.stations if station.operating
               and cities[city].contains_point(station.point)}
        for city, network in snapshot.networks.items()
    }
    observed_stations = {}
    for table in ("coarse_grid_snapshots", "coarse_station_snapshots"):
        for row in db.execute(f"SELECT * FROM {table}"):
            key = _unit_identity(row)
            if key not in units:
                raise ValueError("COARSE_SNAPSHOT_NOT_ALIGNED_WITH_MANIFEST")
            n, community_count = row["independent_sample_count"], row["community_count"]
            if row["coverage"] == "missing":
                if n or community_count or any(row[field] is not None for field in ("rent_p25", "rent_median", "rent_p75")):
                    raise ValueError("MISSING_COARSE_RENTS_MUST_BE_NULL")
            else:
                _rent_amounts(row)
                if not 1 <= community_count <= n or (row["coverage"] == "qualified" and n < 6):
                    raise ValueError("INVALID_COARSE_COVERAGE")
            if table == "coarse_grid_snapshots":
                if not h3.is_valid_cell(row["h3_cell"]) or h3.get_resolution(row["h3_cell"]) != 8:
                    raise ValueError("INVALID_GRID_CELL")
                grid_sizes[key] += n
            else:
                if row["metro_version"] != units[key]["coverage_metro_version"]:
                    raise ValueError("STATION_COVERAGE_VERSION_MISMATCH")
                stations[key] += 1
                covered[key] += row["coverage"] == "qualified"
                observed_stations.setdefault(key, set()).add(row["station_id"])
    for key, unit in units.items():
        quality = unit["quality"]
        if (
            counts[key] != quality["qualified_communities"] or grid_sizes[key] != quality["independent_sample_count"]
            or stations[key] != quality["eligible_stations"] or covered[key] != quality["covered_stations"]
        ):
            raise ValueError("AGGREGATE_COUNTS_DO_NOT_MATCH_QUALITY_EVIDENCE")
        if unit["coverage_metro_version"] == snapshot.traffic_versions(unit["city"]).metro and (
            observed_stations.get(key, set()) != current_stations[unit["city"]]
        ):
            raise ValueError("STATION_COVERAGE_DOES_NOT_MATCH_METRO_ARTIFACT")


def validate_release(directory, expected_release_id, cities, registry, now):
    document = _read_json(safe_artifact(directory, "release_manifest.json"))
    _fields(document, ("schema_version", "release_id", "assembled_at", "algorithm_version", "rent_units",
                       "traffic", "artifacts"))
    if (
        document["schema_version"] != 1 or document["release_id"] != expected_release_id
        or not release_id_valid(expected_release_id)
        or not isinstance(document["algorithm_version"], str) or not document["algorithm_version"].strip()
        or parse_instant(document["assembled_at"]) > now
    ):
        raise ValueError("INVALID_RELEASE_MANIFEST")
    files = {file.relative_to(directory).as_posix() for file in directory.rglob("*") if file.is_file()}
    if files != (set(document["artifacts"]) | {"release_manifest.json"}):
        raise ValueError("UNREGISTERED_OR_MISSING_RELEASE_FILES")
    for relative, record in document["artifacts"].items():
        if file_descriptor(safe_artifact(directory, relative)) != record:
            raise ValueError("RELEASE_ARTIFACT_CHECKSUM_MISMATCH")
    with closing(open_readonly(safe_artifact(directory, "rent_map.db"))) as db:
        verify_database_integrity(db)
        units, sources, references = _verify_units(directory, document, cities, registry, now)
        for city, traffic in document["traffic"].items():
            if city not in cities:
                raise ValueError("UNKNOWN_TRAFFIC_CITY")
            _fields(traffic, TRAFFIC_FIELDS)
            for kind in KINDS:
                path = traffic[f"{kind}_path"]
                references.add(path)
                _transport_shapes(kind, safe_artifact(directory, path))
        if references != document["artifacts"].keys() or not {key[0] for key in units} <= document["traffic"].keys():
            raise ValueError("MISSING_TRAFFIC_OR_UNREFERENCED_ARTIFACT")
        snapshot = _LocalSnapshot(directory, expected_release_id, document)
        _verify_aggregates(db, units, sources, cities, registry, now, snapshot)
    return document
