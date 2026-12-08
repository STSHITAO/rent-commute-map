"""Deterministic multi-objective optimization over community offers."""

from collections import defaultdict
from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray
from pydantic import Field

from ..schemas.optimize import CommuteDetail, Community, Nonnegative, OptimizeRequest, OptimizeResponse, Recommendation
from ..services.geo import distance_km
from .interfaces import RoutingProvider

BASELINE_RADIUS_KM = 1.0
FALLBACK_RADIUS_KM = 3.0
FALLBACK_OFFER_COUNT = 5
MONTHLY_COMMUTE_TRIPS = 44


class CandidateCommunity(Community):
    monthly_fare: Nonnegative = Field(
        description="Combined monthly travel expenses for all workplaces in this request"
    )


def pareto_frontier(objectives: NDArray[np.float64]) -> NDArray[np.intp]:
    """Return the indices of nondominated rows for three minimization objectives."""
    rent, total_commute, commute_diff = objectives.T
    frontier: list[int] = []
    # Lexicographic order ensures later points cannot dominate earlier ones.
    for index in np.lexsort((commute_diff, total_commute, rent)):
        point = objectives[index]
        earlier = objectives[frontier]
        dominated = np.all(earlier <= point, axis=1) & np.any(earlier < point, axis=1)
        if not dominated.any():
            frontier.append(int(index))
    return np.array(frontier, dtype=np.intp)


def workplace_midpoint(request: OptimizeRequest) -> tuple[float, float]:
    latitudes = [workplace.latitude for workplace in request.workplaces]
    longitudes = np.array([workplace.longitude for workplace in request.workplaces])
    # Unwrap around the first workplace for single-city requests near the antimeridian.
    reference = longitudes[0]
    offsets = (longitudes - reference + 180) % 360 - 180
    return float((reference + offsets.mean() + 180) % 360 - 180), float(np.mean(latitudes))


def baseline_rent(request: OptimizeRequest, candidates: Sequence[CandidateCommunity]) -> float | None:
    offers = [candidate for candidate in candidates if candidate.layout == request.layout]
    if not offers:
        return None
    coordinates = [(candidate.longitude, candidate.latitude) for candidate in offers]
    distances = distance_km(workplace_midpoint(request), coordinates)
    rents = np.array([candidate.monthly_rent for candidate in offers])
    for radius in (BASELINE_RADIUS_KM, FALLBACK_RADIUS_KM):
        nearby = distances <= radius
        if nearby.any():
            return float(np.median(rents[nearby]))

    ids = [candidate.id for candidate in offers]
    nearest = np.lexsort((ids, distances))[:FALLBACK_OFFER_COUNT]
    return float(np.median(rents[nearest]))


def route_commutes(
    request: OptimizeRequest, places: Sequence[tuple[float, float]], routing: RoutingProvider,
) -> NDArray[np.float64]:
    targets_by_mode: dict[str, list[str]] = defaultdict(list)
    for index, workplace in enumerate(request.workplaces):
        targets_by_mode[workplace.mode.value].append(str(index))

    minutes = np.full((len(places), len(request.workplaces)), np.inf)
    for row, origin in enumerate(places):
        for mode, target_ids in targets_by_mode.items():
            routed = routing.get_commute_minutes(origin, mode, target_ids)
            for target in target_ids:
                value = routed.get(target, np.inf)
                if np.isfinite(value) and value >= 0:
                    minutes[row, int(target)] = value
    return minutes


def time_limits(request: OptimizeRequest) -> NDArray[np.float64]:
    return np.array([workplace.max_commute_minutes for workplace in request.workplaces])


def monthly_time_cost(request: OptimizeRequest, minutes: NDArray[np.float64]) -> NDArray[np.float64]:
    values = np.array([workplace.time_value_yuan_per_hour for workplace in request.workplaces])
    return MONTHLY_COMMUTE_TRIPS * ((minutes / 60) @ values)


def rank_candidates(
    request: OptimizeRequest,
    candidates: Sequence[CandidateCommunity],
    routing: RoutingProvider,
    baseline: float | None,
    *,
    frontier_limit: int = 0,
) -> tuple[OptimizeResponse, list[Recommendation]]:
    """Return the representative options and optionally the least-cost Pareto entries."""
    if len({candidate.id for candidate in candidates}) != len(candidates):
        raise ValueError("Candidate community IDs must be unique.")

    candidates = [
        candidate for candidate in candidates
        if candidate.layout == request.layout and candidate.monthly_rent <= request.max_monthly_rent
    ]
    minutes = route_commutes(
        request, [(candidate.longitude, candidate.latitude) for candidate in candidates], routing,
    )
    totals = minutes.sum(axis=1)
    valid = (minutes <= time_limits(request)).all(axis=1) & (totals <= request.max_total_commute_minutes)
    if not valid.any():
        return OptimizeResponse(baseline_monthly_rent=baseline), []

    feasible = [candidates[index] for index in np.flatnonzero(valid)]
    minutes, totals = minutes[valid], totals[valid]
    differences = np.ptp(minutes, axis=1)
    rents = np.array([candidate.monthly_rent for candidate in feasible])
    fares = np.array([candidate.monthly_fare for candidate in feasible])
    costs = rents + monthly_time_cost(request, minutes) + fares
    frontier = pareto_frontier(np.column_stack((rents, totals, differences)))

    def render(row: int) -> Recommendation:
        candidate = feasible[row]
        return Recommendation(
            community=Community.model_validate(candidate.model_dump(exclude={"monthly_fare"})),
            commutes=[
                CommuteDetail(workplace=workplace, commute_minutes=float(duration))
                for workplace, duration in zip(request.workplaces, minutes[row], strict=True)
            ],
            total_commute_minutes=float(totals[row]),
            max_commute_diff_minutes=float(differences[row]),
            monthly_fare=candidate.monthly_fare,
            generalized_monthly_cost=float(costs[row]),
            monthly_rent_savings=None if baseline is None else baseline - candidate.monthly_rent,
        )

    def ordered(metric):
        return sorted(frontier, key=lambda row: (metric[row], feasible[row].id))

    metrics = {
        "lowest_rent": rents, "shortest_commute": totals, "most_balanced": differences, "best_value": costs,
    }
    selected = {category: render(ordered(metric)[0]) for category, metric in metrics.items()}
    return (
        OptimizeResponse(baseline_monthly_rent=baseline, **selected),
        [render(row) for row in ordered(costs)[:frontier_limit]],
    )


def optimize(
    request: OptimizeRequest, candidates: Sequence[CandidateCommunity], routing: RoutingProvider,
) -> OptimizeResponse:
    """Recommend four representatives for explicit candidates."""
    response, _ = rank_candidates(request, candidates, routing, baseline_rent(request, candidates))
    return response
