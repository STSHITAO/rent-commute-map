"""Re-evaluate pinned cases with all-station routing and a scalar ranking oracle."""

import argparse
from collections import Counter
from dataclasses import dataclass
from math import inf
from pathlib import Path

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRegistry
from backend.app.db.release_files import checksum
from backend.app.engine.metro_provider import MetroProvider
from backend.app.engine.rent_optimizer import matches_request, optimize_rents
from backend.app.schemas.optimize import OptimizeRequest
from backend.scripts.build_metro_graph import write_artifact
from backend.scripts.export_case_report import build_request, load_cases
from backend.scripts.release_audit import open_release, protect_outputs


@dataclass(frozen=True)
class Option:
    key: str
    rent: float
    minutes: float
    gap: float
    cash: float
    cost: float
    complete: bool


def _oracle(request, homes, planner, result):
    works = request.ordered_workplaces
    current = result.baseline.current_home
    old = {c.workplace_id: c.one_way_minutes for c in current.commutes} if current else {}
    moving = request.moving
    total_cap = request.max_total_commute_minutes
    total_cap = inf if total_cap is None else total_cap
    if moving and moving.no_increase_total_commute:
        total_cap = min(total_cap, sum(old[w.workplace_id] for w in works))
    columns = []
    for w in works:
        cap = w.max_commute_minutes
        if moving and moving.no_increase_each_commute:
            cap = min(cap, old[w.workplace_id])
        column = planner.evaluate_many(
            [h.point for h in homes],
            w.as_wgs84(),
            max_home_walk_minutes=request.max_home_walk_minutes,
            max_commute_minutes=cap,
            safe_pruning=False,
        )
        columns.append((cap, column))
    options = []
    for index, h in enumerate(homes):
        if h.rent > request.max_monthly_rent:
            continue
        routes = [col[index].route for _, col in columns]
        if any(col[index].status == "failed" for _, col in columns):
            return None
        if any(
            r is None
            or r.minutes > cap
            or r.home_walk_minutes > request.max_home_walk_minutes
            or (
                r.mode == "direct_walk"
                and (r.estimate_status != "verified" or r.minutes > request.max_home_walk_minutes)
            )
            for r, (cap, _) in zip(routes, columns, strict=True)
        ):
            continue
        total = sum(r.minutes for r in routes)
        if total > total_cap:
            continue
        actual = result.search.evaluation.routes.get(index)
        if not actual or len(routes) != len(actual):
            return None
        for a, b in zip(actual, routes, strict=True):
            if (
                a.route_id != b.route_id
                or abs(a.minutes - b.minutes) > 1e-8
                or a.fare != b.fare
                or a.fare_order_verified != b.fare_order_verified
            ):
                return None
        cash = inf
        if all(r.fare.fare_fen is not None for r in routes):
            cash = (
                h.rent
                + sum(
                    2 * w.commuting_days_per_month * r.fare.fare_fen
                    for w, r in zip(works, routes, strict=True)
                )
                / 100
            )
        time_cost = sum(
            2 * w.commuting_days_per_month * r.minutes / 60 * w.time_value_yuan_per_hour
            for w, r in zip(works, routes, strict=True)
        )
        options.append(
            Option(
                h.id,
                h.rent,
                total,
                abs(routes[0].minutes - routes[-1].minutes),
                cash,
                cash + time_cost,
                cash < inf and all(r.fare_order_verified for r in routes),
            )
        )
    return options


def compare(request, homes, planner, result):
    options = _oracle(request, homes, planner, result)
    search = result.search
    if options is None or search.evaluation.failed.any():
        return False
    actual = {h.id for h, valid in zip(result.cohort, search.evaluation.feasible, strict=True) if valid}
    if actual != {r.key for r in options}:
        return False
    keys = {
        "lowest_rent": lambda r: (r.rent, r.minutes, r.cash, r.key),
        "shortest_commute": lambda r: (r.minutes, r.rent, r.cash, r.key),
    }
    if request.mode_type == "couple":
        keys["most_balanced"] = lambda r: (r.gap, r.minutes, r.rent, r.key)

    def cost(r):
        return r.cost, r.minutes, r.rent, r.key

    complete = [r for r in options if r.complete]
    if len(complete) == len(options):
        keys["best_value"] = cost
    expected = {name: min(options, key=key).key for name, key in keys.items()} if options else {}
    if expected != {name: row.candidate.id for name, row in search.schemes.items()}:
        return False

    def dominates(a, b):
        return (
            a.cash <= b.cash
            and a.minutes <= b.minutes
            and a.gap <= b.gap
            and (a.cash < b.cash or a.minutes < b.minutes or a.gap < b.gap)
        )

    frontier = [b for b in complete if not any(dominates(a, b) for a in complete)]
    return len(frontier) == search.total_nondominated and [
        r.key for r in sorted(frontier, key=cost)[:20]
    ] == [r.candidate.id for r in search.pareto]


def fare_coverage(network, matrix):
    ids = {s.station_id for s in network.stations if s.operating}
    pairs = {
        (a, b)
        for (a, b, _), cell in matrix.cells.items()
        if a != b and a in ids and b in ids and cell.fare_fen is not None
    }
    count = len(ids) * (len(ids) - 1)
    return {
        "directed_pairs": count,
        "known_pairs": len(pairs),
        "directed_pair_coverage": len(pairs) / count if count else None,
    }


def measure(audit, config, layout, cases):
    snapshot = audit.snapshot
    city = config.city_id
    network = snapshot.metro_network(city)
    fares = snapshot.fare_provider(city)
    planner = MetroProvider(network, config, fare_provider=fares, access_index=snapshot.access_index(city))
    # Recompute access from the complete station set, independently of the release index.
    reference = MetroProvider(network, config, fare_provider=fares)
    counts = Counter()
    for case in cases:
        request = OptimizeRequest.model_validate(build_request(case, network)[0])
        if (
            request.city != city
            or request.layout != layout
            or (request.rental_type, request.price_type) != ("entire", "listing")
        ):
            raise ValueError("Case unit does not match the audited unit")
        works = [w.as_wgs84() for w in request.ordered_workplaces]
        if not all(config.contains_point(p) for p in works):
            raise ValueError("Workplace outside service area")
        unit = next(u for u in snapshot.units if u.accepted and matches_request(u, request))
        homes = snapshot.candidates(unit)
        result = optimize_rents(request, config, homes, planner, works)
        search = result.search
        ev = search.evaluation
        counts[request.mode_type] += 1
        counts["matched"] += int(compare(request, homes, reference, result))
        counts["routing_failed"] += int(ev.failed.any())
        counts["unverified_walk"] += int(ev.unverified_walk.any())
        counts["feasible"] += int(ev.feasible.any())
        counts["best_value"] += int("best_value" in search.schemes)
        routes = [r for index, ok in enumerate(ev.feasible) if ok for r in ev.routes[index]]
        missing = sum(r.fare.fare_fen is None for r in routes)
        tie = sum(not r.fare_order_verified for r in routes)
        counts["routes"] += len(routes)
        counts["known"] += len(routes) - missing
        counts["missing_fare"] += int(missing > 0)
        counts["unverified_tie"] += int(tie > 0)
        counts["missing_or_tie"] += int(bool(missing or tie))
    n = len(cases)
    if not n:
        raise ValueError("No cases to audit")
    return {
        "city": city,
        "layout": layout,
        "manifest_sha256": audit.digest,
        "fixture": audit.fixture,
        **fare_coverage(network, fares.matrix),
        "query_count": n,
        "single": counts["single"],
        "couple": counts["couple"],
        "feasible_queries": counts["feasible"],
        "best_value_count": counts["best_value"],
        "best_value_rate": counts["best_value"] / n,
        "missing_fare_rate": counts["missing_fare"] / n,
        "unverified_tie_rate": counts["unverified_tie"] / n,
        "missing_or_tie_rate": counts["missing_or_tie"] / n,
        "routing_failure_queries": counts["routing_failed"],
        "unverified_walk_queries": counts["unverified_walk"],
        "feasible_routes": counts["routes"],
        "known_route_fares": counts["known"],
        "route_coverage": counts["known"] / counts["routes"] if counts["routes"] else None,
        "oracle_matches": counts["matched"],
        "oracle_agreement": counts["matched"] / n,
        "passed": bool(
            not audit.fixture
            and audit.release_guard_passed
            and counts["matched"] == n
            and counts["single"]
            and counts["couple"]
            and counts["feasible"]
        ),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--releases-dir", type=Path, required=True)
    cli.add_argument("--release-id", required=True)
    cli.add_argument("--city", required=True)
    cli.add_argument("--layout", required=True)
    cli.add_argument("--cases", type=Path, required=True)
    cli.add_argument("--report", type=Path, required=True)
    args = cli.parse_args()
    cities = CityConfigRegistry.load()
    protect_outputs(args.releases_dir, args.report, inputs=(args.cases,))
    audit = open_release(args.releases_dir, args.release_id, cities, SourceRegistry.load())
    digest = checksum(args.cases)
    report = measure(audit, cities[args.city], args.layout, load_cases(args.cases))
    if digest != checksum(args.cases):
        raise ValueError("Input changed")
    write_artifact(args.report, {**report, "cases_sha256": digest})
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
