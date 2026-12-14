"""Evaluate independent, local WGS-84 door-to-door observations against a metro artifact."""

import argparse
import csv
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from math import inf, isfinite
from pathlib import Path

import numpy as np

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.db.release_files import checksum
from backend.app.db.rent_contract import parse_instant
from backend.app.engine.interfaces import RouteResult, RoutingUnavailable
from backend.app.engine.metro_provider import MetroNetwork, MetroProvider
from backend.app.services.geo import Point
from backend.scripts.build_metro_graph import read_json, write_artifact


@dataclass(frozen=True, slots=True)
class TruthReport:
    city: str
    metro_version: str
    truth_version: str
    case_count: int
    evaluated_count: int
    unevaluated_case_ids: list[str]
    mae_minutes: float | None
    p90_minutes: float | None
    passed: bool


def evaluate_truth(config, planner, evidence, metro_version):
    if evidence["schema_version"] != 1 or evidence["city"] != config.city_id or not evidence["version"]:
        raise ValueError("Truth set requires a version and matching city")
    seen, routes = set(), set()
    errors, missing = [], []
    for row in evidence["cases"]:
        case_id = row["case_id"]
        home, work = Point(**row["home"]), Point(**row["workplace"])
        duration = row["observed_minutes"]
        if (
            not case_id or case_id in seen or not row["source_id"] or (home, work) in routes
            or type(duration) not in (int, float) or not isfinite(duration) or duration <= 0
            or not config.contains_point(home) or not config.contains_point(work)
        ):
            raise ValueError("Truth set needs independent, identifiable, in-area trips and valid measured durations")
        seen.add(case_id)
        routes.add((home, work))
        try:
            result, = planner.evaluate_many(
                [home], work, max_home_walk_minutes=inf, max_commute_minutes=inf, safe_pruning=False,
            )
        except RoutingUnavailable:
            result = RouteResult("failed")
        if result.status == "ok" and result.route and isfinite(result.route.minutes):
            errors.append(abs(result.route.minutes - duration))
        else:
            missing.append(case_id)
    mae = float(np.mean(errors)) if errors else None
    p90 = float(np.quantile(errors, .90, method="linear")) if errors else None
    passed = len(errors) >= 100 and not missing and mae <= 5 and p90 <= 10
    return TruthReport(config.city_id, metro_version, evidence["version"], len(seen), len(errors), missing, mae, p90, passed)


def truth_provenance(evidence, calibration, *, now):
    """Legacy WP3 data can measure error, but cannot establish independent acceptance."""
    required = ("observed_at", "evidence_id", "area", "distance_band", "transfers",
                "lines", "home_walk_band", "work_walk_band", "time_condition")
    strata = {k: set() for k in required[2:]}
    training = set()
    evidence_ids, case_ids = set(), set()
    if calibration is not None:
        if calibration["city"] != evidence["city"] or calibration.get("version") == evidence["version"]:
            raise ValueError("Separate same-city calibration and validation inputs are required")
        for row in calibration["cases"]:
            evidence_ids.add(row["evidence_id"])
            case_ids.add(row["case_id"])
            training.add((Point(**row["home"]), Point(**row["workplace"])))
    missing = 0
    for row in evidence["cases"]:
        if any(row.get(k) is None or not str(row[k]).strip() for k in required):
            missing += 1
            continue
        if (row["case_id"] in case_ids or row["evidence_id"] in evidence_ids or
                (Point(**row["home"]), Point(**row["workplace"])) in training):
            raise ValueError("Calibration overlap or repeated evidence")
        if parse_instant(row["observed_at"]) > now:
            raise ValueError("Future traffic evidence")
        evidence_ids.add(row["evidence_id"])
        for key in strata:
            strata[key].add(str(row[key]).strip())
    sufficient = (not missing and {"core", "outer"} <= strata["area"]
                  and {"short", "long"} <= strata["distance_band"]
                  and {"0", "1", "2+"} <= strata["transfers"]
                  and all(len(strata[k]) >= 2 for k in ("lines", "home_walk_band", "work_walk_band")))
    return {"independence_checked": bool(sufficient and calibration is not None),
            "missing_provenance_count": missing, "stratum_counts": {k: len(v) for k, v in strata.items()}}


def load_truth(path, city, csv_version=None):
    if path.suffix.lower() != ".csv":
        return read_json(path)
    if not csv_version:
        raise ValueError("CSV truth input requires --truth-version")
    with path.open(encoding="utf-8-sig", newline="") as source:
        cases = [
            {**row, "case_id": row["case_id"], "source_id": row["source_id"],
             "home": {"lat": float(row["home_lat"]), "lng": float(row["home_lng"])},
             "workplace": {"lat": float(row["workplace_lat"]), "lng": float(row["workplace_lng"])},
             "observed_minutes": float(row["observed_minutes"])}
            for row in csv.DictReader(source)
        ]
    return {"schema_version": 1, "city": city, "version": csv_version, "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--metro", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, help="JSON calibration ledger. Supply an explicit empty set if unused.")
    parser.add_argument("--truth-version", help="Evidence version for CSV truth input")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    config = CityConfigRegistry.load(args.config_dir).get(args.city)
    network = MetroNetwork.load(args.metro)
    if not config or network.city != args.city or not network.version:
        parser.error("Expected a city config and a matching versioned metro artifact")
    try:
        paths = [args.metro, args.truth, args.report] + ([args.calibration] if args.calibration else [])
        if len({p.resolve() for p in paths}) != len(paths):
            raise ValueError("Traffic inputs and report must use distinct paths")
        evidence = load_truth(args.truth, args.city, args.truth_version)
        provenance = truth_provenance(evidence, read_json(args.calibration) if args.calibration else None,
                                     now=datetime.now(timezone.utc))
        report = evaluate_truth(config, MetroProvider(network, config), evidence, network.version)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    passed = report.passed and (args.calibration is None or provenance["independence_checked"])
    write_artifact(args.report, {**asdict(report), **provenance, "passed": passed,
                                 "metro_sha256": checksum(args.metro), "truth_sha256": checksum(args.truth),
                                 "calibration_sha256": checksum(args.calibration) if args.calibration else None})
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
