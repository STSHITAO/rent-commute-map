"""Construct, verify and atomically activate immutable production releases."""

import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from ..engine.metro_provider import MetroNetwork
from . import production_preflight as preflight
from .release_files import atomic_json, checksum, file_descriptor, locked_file, release_id_valid, safe_artifact
from .release_guards import KINDS, TRAFFIC_FIELDS, validate_release
from .release_schema import PRODUCTION_DDL, open_readonly
from .rent_aggregation import prepare_unit
from .rent_contract import local_day, parse_instant, timestamp


def _read_json(path):
    return json.loads(path.read_bytes())


def _scope(row):
    return tuple(row[key] for key in ("city", "layout", "rental_type", "price_type"))


def _insert(db, table, rows):
    for row in rows:
        columns = ", ".join(row)
        markers = ", ".join("?" for _ in row)
        db.execute(f"INSERT INTO {table}({columns}) VALUES ({markers})", tuple(row.values()))


def _stage_traffic(staged, prior_dir, previous, incoming, traffic_dir, cities):
    resulting = {}
    for city in sorted(previous.keys() | incoming.keys()):
        if city not in cities:
            raise ValueError("UNKNOWN_TRAFFIC_CITY")
        if city in incoming:
            source, record = traffic_dir, incoming[city]
        else:
            source, record = prior_dir, previous[city]
        if set(record) != TRAFFIC_FIELDS:
            raise ValueError("INCOMPLETE_TRAFFIC_ARTIFACT_RECORD")
        output = {}
        for kind in KINDS:
            relative = f"traffic/{city}/{kind}.json"
            target = safe_artifact(staged, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(safe_artifact(source, record[f"{kind}_path"]), target)
            output[f"{kind}_path"] = relative
            output[f"{kind}_version"] = record[f"{kind}_version"]
        resulting[city] = output
    return resulting


def _prepare_units(db, store, plans, networks, holdouts, matches, now):
    keys = [plan.unit_key for plan in plans]
    if len(keys) != len(set(keys)):
        raise ValueError("DUPLICATE_RENT_PUBLICATION_UNIT")
    training_identities = set()
    batch_ids = sorted({batch_id for plan in plans for batch_id in plan.batch_ids})
    if batch_ids:
        placeholders = ",".join("?" for _ in batch_ids)
        rows = db.execute(
            f"""SELECT b.source_id, l.source_listing_id FROM batch_observation_links l
                JOIN collection_batches b USING(batch_id) WHERE batch_id IN ({placeholders})""",
            batch_ids,
        )
        training_identities = {matches.key(tuple(row)) for row in rows}
    return [
        prepare_unit(store, plan, networks[plan.city], holdouts, matches, now=now, db=db,
                     training_identities=training_identities)
        for plan in plans
    ]


def assess(store, plans, networks, holdouts, matches, *, now):
    with store.read() as db:
        return [{**unit.evidence, "diagnostics": unit.diagnostics} for unit in _prepare_units(db, store, plans, networks, holdouts, matches, now)]


def _write_rent_db(path, previous_path, replacements):
    with closing(sqlite3.connect(path)) as db:
        if previous_path:
            with closing(open_readonly(previous_path)) as previous:
                previous.backup(db)
        else:
            db.executescript(PRODUCTION_DDL)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            for unit in replacements:
                for table in ("community_rent_snapshots", "coarse_grid_snapshots", "coarse_station_snapshots"):
                    db.execute(
                        f"DELETE FROM {table} WHERE city=? AND layout=? AND rental_type=? AND price_type=?",
                        _scope(unit.manifest),
                    )
            db.execute(
                """DELETE FROM communities
                   WHERE NOT EXISTS (SELECT 1 FROM community_rent_snapshots r
                       WHERE r.city=communities.city AND r.community_id=communities.community_id)"""
            )
            for unit in replacements:
                for item in unit.communities:
                    existing = db.execute(
                        "SELECT * FROM communities WHERE city=? AND community_id=?", (item["city"], item["community_id"]),
                    ).fetchone()
                    if existing is not None and dict(existing) != item:
                        raise ValueError("CATALOG_CHANGE_CONFLICTS_WITH_RETAINED_UNITS")
                    if existing is None:
                        _insert(db, "communities", [item])
                _insert(db, "community_rent_snapshots", unit.rents)
                _insert(db, "coarse_grid_snapshots", unit.grids)
                _insert(db, "coarse_station_snapshots", unit.stations)


def _unit_manifests(staged, previous_dir, previous_units, replacements):
    new_units = {_scope(unit.manifest): unit for unit in replacements}
    retained = {}
    for unit in previous_units:
        key = _scope(unit)
        if key in new_units:
            # A version identifies a single frozen observation cohort even across packaging releases.
            if unit["rent_version"] == new_units[key].manifest["rent_version"]:
                raise ValueError("RENT_VERSION_ALREADY_USED_FOR_UNIT")
        else:
            copy_to = safe_artifact(staged, unit["evidence_path"])
            copy_to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(safe_artifact(previous_dir, unit["evidence_path"]), copy_to)
            retained[key] = unit
    for key, unit in new_units.items():
        relative = f"evidence/{'/'.join(key)}.json"
        target = safe_artifact(staged, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(target, unit.evidence)
        retained[key] = {**unit.manifest, "evidence_path": relative}
    return [retained[key] for key in sorted(retained)]


class ReleasePublisher:
    def __init__(self, root: Path, cities, sources):
        self.root = root.resolve()
        self.cities = cities
        self.sources = sources
        self.releases = self.root / "releases"
        self.receipts = self.root / ".release-receipts"
        self.pointer = self.root / "active_manifest.json"

    def _layout(self):
        self.root.mkdir(parents=True, exist_ok=True)
        if self.pointer.is_symlink():
            raise ValueError("ACTIVE_POINTER_MUST_NOT_BE_A_SYMLINK")
        for directory in (self.releases, self.receipts):
            if directory.is_symlink():
                raise ValueError("RELEASE_STORAGE_MUST_NOT_BE_A_SYMLINK")
            directory.mkdir(exist_ok=True)

    def _ledger(self, release_id):
        return safe_artifact(self.receipts, release_id + ".preflight")

    def _history(self, release_id, now, *, rollback=False):
        if not release_id_valid(release_id):
            raise ValueError("INVALID_RELEASE_ID")
        directory = safe_artifact(self.releases, release_id)
        receipt_path = safe_artifact(self.receipts, release_id + ".json")
        receipt = _read_json(receipt_path)
        digest = checksum(safe_artifact(directory, "release_manifest.json"))
        if receipt != {"release_id": release_id, "manifest_sha256": digest}:
            raise ValueError("HISTORICAL_RELEASE_MANIFEST_CHECKSUM_MISMATCH")
        manifest = validate_release(directory, release_id, self.cities, self.sources, now)
        ledger = _read_json(self._ledger(release_id))
        if ledger["binding"]["manifest_sha256"] != digest:
            raise ValueError("PREFLIGHT_HISTORY_MISMATCH")
        if rollback:
            bound = preflight.binding(self, directory, manifest, {}, ledger["binding"])
            if preflight.verify(self, directory, manifest, bound) != ledger:
                raise ValueError("PREFLIGHT_HISTORY_MISMATCH")
        return directory, manifest, receipt

    def _verify_new_rent_versions(self, replacements):
        incoming = {(*_scope(unit.manifest), unit.manifest["rent_version"]) for unit in replacements}
        if not incoming:
            return
        for path in self.receipts.glob("*.json"):
            receipt = _read_json(path)
            directory = safe_artifact(self.releases, receipt["release_id"])
            historical = safe_artifact(directory, "release_manifest.json")
            if checksum(historical) != receipt["manifest_sha256"]:
                raise ValueError("HISTORICAL_RELEASE_MANIFEST_CHECKSUM_MISMATCH")
            document = _read_json(historical)
            if any((*_scope(unit), unit["rent_version"]) in incoming for unit in document["rent_units"]):
                raise ValueError("RENT_VERSION_ALREADY_USED_FOR_UNIT")

    def _active(self, now):
        if not self.pointer.exists():
            return None, {"rent_units": [], "traffic": {}, "algorithm_version": None}
        active = _read_json(self.pointer)
        directory, manifest, receipt = self._history(active["release_id"], now)
        if active != receipt:
            raise ValueError("ACTIVE_POINTER_CHECKSUM_MISMATCH")
        return directory, manifest

    def rollback(self, release_id, *, now=None):
        self._layout()
        with locked_file(self.root / ".release-publish.lock"):
            now = parse_instant(now or datetime.now(timezone.utc))
            _, _, receipt = self._history(release_id, now, rollback=True)
            atomic_json(self.pointer, receipt)
            return receipt

    def publish(
        self, release_id, *, store=None, plans=(), holdouts=(), matches=None, traffic=None, traffic_dir=None,
        algorithm_version=None, now=None, prepare_only=False,
    ):
        self._layout()
        if not release_id_valid(release_id):
            raise ValueError("INVALID_RELEASE_ID")
        traffic = traffic or {}
        if traffic and traffic_dir is None:
            raise ValueError("A directory is required for relative traffic inputs")
        if plans and (store is None or matches is None):
            raise ValueError("A local observation store and listing identity map are required for rent updates")
        with locked_file(self.root / ".release-publish.lock"):
            now = parse_instant(now or datetime.now(timezone.utc))
            target = safe_artifact(self.releases, release_id)
            receipt_path = safe_artifact(self.receipts, release_id + ".json")
            if target.exists() or receipt_path.exists():
                raise ValueError("RELEASE_ID_ALREADY_EXISTS")
            old_dir, old = self._active(now)
            previous = _read_json(self._ledger(old["release_id"]))["binding"] if old_dir else None
            private = preflight.candidate_root(self.root, release_id)
            prior_build = safe_artifact(private, f"releases/{release_id}/release_manifest.json")
            assembled = now
            if prior_build.exists() and not prepare_only:
                assembled = parse_instant(_read_json(prior_build)["assembled_at"])
                if assembled > now:
                    raise ValueError("PREFLIGHT_FUTURE_CANDIDATE")
            version = algorithm_version if algorithm_version is not None else old["algorithm_version"]
            if not isinstance(version, str) or not version.strip():
                raise ValueError("ALGORITHM_VERSION_REQUIRED")
            with TemporaryDirectory(prefix=".staging-", dir=self.releases) as staging:
                staged = Path(staging)
                transport = _stage_traffic(staged, old_dir, old["traffic"], traffic, traffic_dir, self.cities)
                networks = {
                    city: MetroNetwork.load(safe_artifact(staged, transport[city]["metro_path"]))
                    for city in sorted({plan.city for plan in plans})
                }
                incoming = {}
                if plans:
                    with store.read() as db:
                        prepared = _prepare_units(db, store, plans, networks, holdouts, matches, assembled)
                        incoming = preflight.inputs(db, plans, holdouts, matches, store)
                else:
                    prepared = []
                accepted = [unit for unit in prepared if unit.accepted]
                reports = [unit.evidence for unit in prepared]
                if not accepted and not traffic and (old_dir is None or version == old["algorithm_version"]):
                    return {"published": False, "release_id": None, "reports": reports}
                if not accepted and old_dir is None and plans:
                    return {"published": False, "release_id": None, "reports": reports}
                if any(local_day(assembled, self.cities[u.manifest["city"]]) !=
                       local_day(now, self.cities[u.manifest["city"]]) for u in accepted):
                    raise ValueError("PREFLIGHT_PREPARE_AGAIN_ON_PUBLICATION_DAY")
                self._verify_new_rent_versions(accepted)
                units = _unit_manifests(staged, old_dir, old["rent_units"], accepted)
                _write_rent_db(staged / "rent_map.db", old_dir / "rent_map.db" if old_dir else None, accepted)
                manifest = {
                    "schema_version": 1, "release_id": release_id, "assembled_at": timestamp(assembled),
                    "algorithm_version": version, "rent_units": units, "traffic": transport,
                    "artifacts": {
                        file.relative_to(staged).as_posix(): file_descriptor(file)
                        for file in sorted(staged.rglob("*")) if file.is_file()
                    },
                }
                manifest_path = staged / "release_manifest.json"
                atomic_json(manifest_path, manifest)
                validate_release(staged, release_id, self.cities, self.sources, now)
                replacements = {preflight.unit_name(u.manifest): incoming[preflight.unit_name(u.manifest)]
                                for u in accepted}
                bound = preflight.binding(self, staged, manifest, replacements, previous)
                if prepare_only:
                    if private.exists():
                        raise ValueError("PREFLIGHT_CANDIDATE_ALREADY_EXISTS")
                    prior_build.parent.parent.mkdir(parents=True)
                    os.replace(staged, prior_build.parent)
                    atomic_json(private / "binding.json", bound)
                    return {"published": False, "prepared": True, "release_id": release_id,
                            "binding_sha256": preflight.digest(bound), "reports": reports}
                if prior_build.exists() and checksum(prior_build) != bound["manifest_sha256"]:
                    raise ValueError("PREFLIGHT_REBUILD_MISMATCH")
                ledger = preflight.verify(self, staged, manifest, bound)
                receipt = {"release_id": release_id, "manifest_sha256": checksum(manifest_path)}
                os.replace(staged, target)
                atomic_json(self._ledger(release_id), ledger)
                atomic_json(receipt_path, receipt)
                atomic_json(self.pointer, receipt)
            return {"published": True, "release_id": release_id, "reports": reports}
