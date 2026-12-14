"""Assess, publish or roll back a local immutable quarterly release."""

import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.db.quality_gate import HoldoutSample, ListingMatches, MatchEvidence
from backend.app.db.raw_store import DEFAULT_RAW_DB, ROOT, RawObservationStore
from backend.app.db.release_files import atomic_json, safe_artifact
from backend.app.db.release_publisher import ReleasePublisher, assess
from backend.app.db.release_reader import LocalReleaseSource, ReleaseUnavailable
from backend.app.db.rent_contract import UnitPlan
from backend.app.engine.metro_provider import MetroNetwork


def _json(input_path, default):
    return json.loads(input_path.read_text(encoding="utf-8-sig")) if input_path else default


def load_holdouts(path):
    if path and path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as source:
            return tuple(HoldoutSample.model_validate({**row, "monthly_rent": float(row["monthly_rent"])})
                         for row in csv.DictReader(source))
    return tuple(HoldoutSample.model_validate(row) for row in _json(path, []))


def _report(path, payload):
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, payload)
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_REGISTRY)
    parser.add_argument("--raw-db", type=Path, default=DEFAULT_RAW_DB)
    modes = parser.add_subparsers(dest="mode", required=True)
    review = modes.add_parser("assess", help="Calculate per-unit acceptance and optionally save an aggregate-only report")
    review.add_argument("--plans", type=Path, required=True)
    publish = modes.add_parser("publish", help="Build and activate an immutable aggregate release")
    prepare = modes.add_parser("prepare", help="Stage an isolated candidate for independent verification")
    for command in publish, prepare:
        command.add_argument("--release-id", required=True)
        command.add_argument("--algorithm-version")
        command.add_argument("--plans", type=Path)
    for command in review, publish, prepare:
        command.add_argument("--holdouts", type=Path)
        command.add_argument("--matches", type=Path)
        command.add_argument("--traffic", type=Path, help="City-to-traffic mapping with paths relative to this JSON")
        command.add_argument("--report", type=Path)
    rollback = modes.add_parser("rollback", help="Revalidate and activate a retained release")
    rollback.add_argument("--release-id", required=True)
    args = parser.parse_args()
    try:
        now = datetime.now(timezone.utc)
        cities = CityConfigRegistry.load(args.config_dir)
        sources = SourceRegistry.load(args.sources)
        publisher = ReleasePublisher(args.root, cities, sources)
        report_path = getattr(args, "report", None)
        if report_path:
            output = report_path.resolve()
            if output.suffix.lower() != ".json" or output in (publisher.pointer, args.raw_db.resolve()) or any(
                output.is_relative_to(directory) for directory in (publisher.releases, publisher.receipts)
            ):
                parser.error("Write quality reports to a local JSON file outside the immutable release")
        if args.mode == "rollback":
            _report(None, publisher.rollback(args.release_id, now=now))
            return 0
        plans = tuple(UnitPlan.model_validate(row) for row in _json(args.plans, []))
        holdouts = load_holdouts(args.holdouts)
        matches = ListingMatches(MatchEvidence.model_validate(row) for row in _json(args.matches, []))
        traffic = _json(args.traffic, {})
        traffic_dir = args.traffic.resolve().parent if args.traffic else None
        if args.mode == "assess" and not plans:
            parser.error("At least one unit plan is required")
        if plans and not args.raw_db.is_file():
            parser.error("Import observations into --raw-db first")
        store = RawObservationStore(args.raw_db, cities, sources) if plans else None
        if args.mode == "assess":
            snapshot = LocalReleaseSource(args.root).pin()
            networks = {}
            for city in {plan.city for plan in plans}:
                if city in traffic:
                    path = safe_artifact(traffic_dir, traffic[city]["metro_path"])
                    networks[city] = MetroNetwork.load(path)
                elif snapshot and snapshot.metro_network(city):
                    networks[city] = snapshot.metro_network(city)
                else:
                    parser.error("Assessment requires a metro artifact for each plan city")
            reports = assess(store, plans, networks, holdouts, matches, now=now)
            _report(args.report, {"reports": reports})
            return 0 if all(row["quality"]["accepted"] for row in reports) else 1
        if not plans and not traffic and args.algorithm_version is None:
            parser.error("Provide a rent plan, traffic update, or algorithm version")
        result = publisher.publish(
            args.release_id, store=store, plans=plans, holdouts=holdouts, matches=matches, traffic=traffic,
            traffic_dir=traffic_dir, algorithm_version=args.algorithm_version, now=now,
            prepare_only=args.mode == "prepare",
        )
        _report(args.report, result)
        return 0 if result["published"] or result.get("prepared") else 1
    except ValidationError as error:
        parser.error(", ".join(f"{item['loc']}: {item['type']}" for item in error.errors(include_input=False)))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, ReleaseUnavailable) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
