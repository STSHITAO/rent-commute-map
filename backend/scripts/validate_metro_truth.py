"""Evaluate independent, local WGS-84 door-to-door observations against a metro artifact."""

import argparse
from dataclasses import asdict, dataclass
from math import inf, isfinite
from pathlib import Path

import numpy as np

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--metro", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    config = CityConfigRegistry.load(args.config_dir).get(args.city)
    network = MetroNetwork.load(args.metro)
    if not config or network.city != args.city or not network.version:
        parser.error("Expected a city config and a matching versioned metro artifact")
    report = evaluate_truth(config, MetroProvider(network, config), read_json(args.truth), network.version)
    write_artifact(args.report, asdict(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
