"""Shared read-only release selection for acceptance and case tools."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from backend.app.db.release_files import checksum, safe_artifact
from backend.app.db.release_guards import validate_release
from backend.app.db.release_reader import LocalReleaseSource, ReleaseSnapshot
from backend.app.db.rent_contract import local_day, parse_instant


def contains_benchmark_seed(value):
    if isinstance(value, str):
        return "benchmark_seed" in value.casefold()
    if isinstance(value, dict):
        return any(contains_benchmark_seed(item) for pair in value.items() for item in pair)
    if isinstance(value, (list, tuple)):
        return any(contains_benchmark_seed(item) for item in value)
    return False


def _fixture_marker(value):
    return bool(re.search(r"(?:^|[^a-z])(?:fixture|synthetic|demo|test)(?:$|[^a-z])|夹具|演示|模拟|测试|样例", value.casefold()))


@dataclass(frozen=True)
class AuditedRelease:
    snapshot: ReleaseSnapshot
    directory: Path
    digest: str
    release_guard_passed: bool
    publication_verified: bool
    fixture: bool
    now: datetime

    def pin(self, release_id=None):
        return self.snapshot if release_id in (None, self.snapshot.release_id) else None

    def today(self, config):
        return local_day(self.now, config)

    def metadata(self, city, layout, *, rental_type="entire", price_type="listing"):
        unit = next((unit for unit in self.snapshot.units if
                     (unit.city, unit.layout, unit.rental_type, unit.price_type) == (city.city_id, layout, rental_type, price_type)), None)
        coverage = unit.coverage if unit else None
        versions = self.snapshot.traffic_versions(city.city_id)
        return {
            "release_id": self.snapshot.release_id, "manifest_sha256": self.digest,
            "city": city.city_id, "layout": layout, "algorithm_version": self.snapshot.algorithm_version,
            "rent_version": unit.rent_version if unit else None, "metro_version": versions.metro,
            "fare_version": versions.fare, "access_version": versions.access, "places_version": versions.places,
            "observed_from": unit.observed_from.isoformat() if unit else None,
            "observed_to": unit.observed_to.isoformat() if unit else None,
            "published_at": unit.published_at.isoformat() if unit else None,
            "freshness": unit.freshness(self.today(city)) if unit else None,
            "coverage_metro_version": unit.coverage_metro_version if unit else None,
            "approved_source_ids": sorted(unit.approved_source_ids) if unit else [],
            "qualified_communities": coverage.qualified_communities if coverage else 0,
            "covered_stations": coverage.covered_stations if coverage else 0,
            "eligible_stations": coverage.eligible_stations if coverage else 0,
            "release_guard_passed": self.release_guard_passed, "publication_verified": self.publication_verified,
            "fixture": self.fixture,
            "unit_accepted": bool(unit and unit.accepted),
            "publicly_open": city.service_area.status == "verified" and layout in city.open_layouts and
            (rental_type, price_type) == ("entire", "listing"),
        }


def protect_outputs(releases_dir, *outputs, inputs=()):
    archive = releases_dir.resolve()
    paths = {path.resolve() for path in outputs}
    input_paths = {path.resolve() for path in inputs}
    if len(paths) != len(outputs) or paths.intersection(input_paths) or any(
        path.is_relative_to(archive) or path.is_relative_to(archive.parent / ".release-receipts")
        or path == archive.parent / "active_manifest.json" for path in paths
    ):
        raise ValueError("Outputs must be distinct and outside release storage and inputs")


def open_release(releases_dir, release_id, registry, sources, *, now=None, fixture=False):
    now = parse_instant(now or datetime.now(timezone.utc))
    directory = releases_dir.resolve()
    snapshot = LocalReleaseSource(directory.parent, releases_dir=directory).pin(release_id)
    if snapshot is None:
        raise ValueError("No active or explicitly retained release found")
    selected = safe_artifact(directory, snapshot.release_id)
    manifest_file = safe_artifact(selected, "release_manifest.json")
    manifest = json.loads(manifest_file.read_bytes())
    digest = checksum(manifest_file)
    if snapshot.manifest_sha256 != digest:
        raise ValueError("Release manifest changed after it was pinned")
    approved = {source_id for unit in snapshot.units for source_id in unit.approved_source_ids}
    provenance_fields = [snapshot.release_id, snapshot.algorithm_version, *approved, *(unit.city for unit in snapshot.units)]
    for source in approved:
        if source in sources:
            provenance_fields.extend((sources[source].provider, sources[source].license_or_authorization))
    fixture = fixture or any(map(_fixture_marker, provenance_fields)) or contains_benchmark_seed(manifest)
    try:
        validate_release(selected, snapshot.release_id, registry, sources, now)
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, ArithmeticError):
        # An older or unaccepted readable snapshot may be used for diagnostics.
        guard_passed = False
    else:
        guard_passed = True
    if checksum(manifest_file) != digest:
        raise ValueError("Release manifest changed during validation")
    proof = {"release_id": snapshot.release_id, "manifest_sha256": digest}
    pointer = directory.parent / "active_manifest.json"
    receipt = directory.parent / ".release-receipts" / f"{snapshot.release_id}.json"
    publication = False
    for path in (pointer, receipt):
        if path.is_file() and not path.is_symlink():
            try:
                if json.loads(path.read_bytes()) == proof:
                    publication = True
                    break
            except (OSError, ValueError):
                continue
    return AuditedRelease(snapshot, selected, digest, guard_passed, publication, fixture, now)
