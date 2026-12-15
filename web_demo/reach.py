"""Explain commute constraints in memory. Never persist the workplace or request."""

from dataclasses import replace
from math import ceil, inf, isfinite

import numpy as np

from backend.app.demo import select_rows
from backend.app.engine.interfaces import RoutingUnavailable
from backend.app.engine.moving_baseline import current_baseline
from backend.app.engine.optimizer import FullCohortOptimizer


def nearest_access(city, point):
    """Fastest work-end access, independent of the residential walking cap."""
    router = city.routing
    times = router.access.work_walks(point, inf)
    indices = np.flatnonzero(router.operating & np.isfinite(times))
    if not len(indices):
        return dict(station=None, walk=None, model=None)
    i = indices[times[indices].argmin()]
    station = city.graph.stations[i]
    minutes = float(times[i])
    detail = router.access.describe(point, station.station_id, minutes)
    return dict(station=station.name, walk=minutes, model=detail["model"])


def _suggest(solver, times, totals, eligible):
    """Minimize added minutes across caps, then worst personal increase and total trip time."""
    base = solver.limits
    choices = []
    for i in np.flatnonzero(eligible):
        personal = tuple(
            limit if t <= limit else ceil(t) for limit, t in zip(base.personal, times[i], strict=True)
        )
        total = base.total if base.total is None or totals[i] <= base.total else ceil(totals[i])
        extra = [new - old for new, old in zip(personal, base.personal, strict=True)]
        added = sum(extra) + (0 if total is None else total - base.total)
        choices.append((added, max(extra), totals[i], personal, total))
    if not choices:
        return None
    _, _, _, personal, total = min(choices)
    # Re-run with the exact caps that will appear on the user's button.
    confirmed = solver.evaluate(replace(base, personal=personal, total=total))
    if confirmed.failed.any() or not confirmed.feasible.any():
        return None
    return dict(
        limits={w.workplace_id: value for w, value in zip(solver.works, personal, strict=True)},
        total=total,
        count=int(confirmed.feasible.sum()),
    )


def explain(city, body, works):
    """Count independent personal matches, the intersection, the sum cap and moving constraints."""
    selected, _, _, _ = select_rows(
        city, body.layout, body.rental_type, body.price_type, body.price_mode, body.min_samples
    )
    budget = [h for h in selected.values() if h.rent <= body.max_monthly_rent]
    limit = body.max_home_walk_minutes
    homes = [h for h in budget if city.routing.access.walks(h.point, limit).min() <= limit]
    baseline = current_baseline(body, city.cfg, city.routing, works)
    solver = FullCohortOptimizer(body, homes, city.routing, works, current=baseline)
    points = [h.point for h in homes]
    times = np.full((len(homes), len(works)), inf)
    failed = np.zeros(len(homes), dtype=bool)
    people = []
    # The joint optimizer discards a whole row when one person's time exceeds
    # their cap. Independent, unbounded columns preserve the other person's time.
    for j, (work, point) in enumerate(zip(solver.works, works, strict=True)):
        if points:
            try:
                routes = city.routing.evaluate_many(
                    points, point, max_home_walk_minutes=limit, max_commute_minutes=inf, safe_pruning=False
                )
                if len(routes) != len(points):
                    raise RoutingUnavailable("Incomplete route vector")
                for i, result in enumerate(routes):
                    if result.status == "failed":
                        failed[i] = True
                    elif result.status == "ok" and result.route:
                        times[i, j] = result.route.minutes
            except RoutingUnavailable:
                failed[:] = True
        fastest = float(times[:, j].min(initial=inf))
        people.append(
            dict(
                id=work.workplace_id,
                count=int((times[:, j] <= work.max_commute_minutes).sum()),
                fastest=fastest if isfinite(fastest) else None,
                **nearest_access(city, point),
            )
        )
    totals = times.sum(axis=1)
    both = (times <= solver.limits.personal).all(axis=1)
    total = both if solver.limits.total is None else both & (totals <= solver.limits.total)
    movable = (
        np.isfinite(totals)
        & (times <= solver.moving_individual_caps).all(axis=1)
        & (totals <= solver.moving_total_cap)
    )
    final = total & movable
    suggestion = None
    if not final.any() and not failed.any():
        suggestion = _suggest(solver, times, totals, movable)
    return dict(
        people=people,
        budget_count=len(budget),
        home_count=len(homes),
        both_count=int(both.sum()),
        total_count=int(total.sum()),
        final_count=int(final.sum()),
        min_total=float(totals[both].min()) if both.any() else None,
        failures=int(failed.sum()),
        suggestion=suggestion,
    )
