"""Deterministic multi-objective optimization over supplied community offers."""

from collections import defaultdict
from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray
from pydantic import Field

from ..schemas.optimize import (
    CommuteDetail,
    Community,
    Nonnegative,
    OptimizeRequest,
    OptimizeResponse,
    Recommendation,
)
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


def _baseline_rent(
    request: OptimizeRequest, candidates: Sequence[CandidateCommunity]
) -> float | None:
    local_offers = [candidate for candidate in candidates if candidate.layout == request.layout]
    if not local_offers:
        return None

    workplace_latitudes = [workplace.latitude for workplace in request.workplaces]
    workplace_longitudes = np.array([workplace.longitude for workplace in request.workplaces])
    # Unwrap around the first workplace for single-city requests near the antimeridian.
    reference_lon = workplace_longitudes[0]
    longitude_offsets = (workplace_longitudes - reference_lon + 180) % 360 - 180
    midpoint = (reference_lon + longitude_offsets.mean(), np.mean(workplace_latitudes))
    coordinates = [(candidate.longitude, candidate.latitude) for candidate in local_offers]
    distances = distance_km(midpoint, coordinates)
    rents = np.array([candidate.monthly_rent for candidate in local_offers])
    for radius in (BASELINE_RADIUS_KM, FALLBACK_RADIUS_KM):
        nearby = distances <= radius
        if nearby.any():
            return float(np.median(rents[nearby]))

    ids = [candidate.id for candidate in local_offers]
    nearest = np.lexsort((ids, distances))[:FALLBACK_OFFER_COUNT]
    return float(np.median(rents[nearest]))


def optimize(
    request: OptimizeRequest,
    candidates: Sequence[CandidateCommunity],
    routing: RoutingProvider,
) -> OptimizeResponse:
    """Recommend four representatives from the feasible three-objective frontier."""
    if len({candidate.id for candidate in candidates}) != len(candidates):
        raise ValueError("Candidate community IDs must be unique.")

    baseline_rent = _baseline_rent(request, candidates)
    all_rents = np.array([candidate.monthly_rent for candidate in candidates])
    layouts = np.array([candidate.layout for candidate in candidates], dtype=str)
    eligible = np.flatnonzero((all_rents <= request.max_monthly_rent) & (layouts == request.layout))
    if not eligible.size:
        return OptimizeResponse(baseline_monthly_rent=baseline_rent)

    targets_by_mode: dict[str, list[str]] = defaultdict(list)
    for index, workplace in enumerate(request.workplaces):
        targets_by_mode[workplace.mode.value].append(str(index))

    minutes = np.full((eligible.size, len(request.workplaces)), np.inf)
    for row, candidate_index in enumerate(eligible):
        candidate = candidates[candidate_index]
        origin = (candidate.longitude, candidate.latitude)
        for mode, target_ids in targets_by_mode.items():
            routed_minutes = routing.get_commute_minutes(origin, mode, target_ids)
            for target_id in target_ids:
                minutes[row, int(target_id)] = routed_minutes.get(target_id, np.inf)

    per_person_limits = np.array([workplace.max_commute_minutes for workplace in request.workplaces])
    valid_minutes = np.isfinite(minutes) & (minutes >= 0) & (minutes <= per_person_limits)
    valid_routes = valid_minutes.all(axis=1)
    minutes = minutes[valid_routes]
    eligible = eligible[valid_routes]
    total_minutes = minutes.sum(axis=1)
    within_total_limit = total_minutes <= request.max_total_commute_minutes
    feasible = eligible[within_total_limit]
    if not feasible.size:
        return OptimizeResponse(baseline_monthly_rent=baseline_rent)

    minutes = minutes[within_total_limit]
    total_minutes = total_minutes[within_total_limit]
    commute_diff = np.ptp(minutes, axis=1)
    rents = all_rents[feasible]
    fares = np.array([candidates[index].monthly_fare for index in feasible])
    time_values = np.array([workplace.time_value_yuan_per_hour for workplace in request.workplaces])
    generalized_cost = rents + MONTHLY_COMMUTE_TRIPS * ((minutes / 60) @ time_values) + fares

    frontier = pareto_frontier(np.column_stack((rents, total_minutes, commute_diff)))
    scores = {
        "lowest_rent": rents,
        "shortest_commute": total_minutes,
        "most_balanced": commute_diff,
        "best_value": generalized_cost,
    }
    recommendations: dict[str, Recommendation] = {}
    for category, metric in scores.items():
        row = min(frontier, key=lambda index: (metric[index], candidates[feasible[index]].id))
        candidate = candidates[feasible[row]]
        recommendations[category] = Recommendation(
            community=Community.model_validate(candidate.model_dump(exclude={"monthly_fare"})),
            commutes=[
                CommuteDetail(workplace=workplace, commute_minutes=float(duration))
                for workplace, duration in zip(request.workplaces, minutes[row], strict=True)
            ],
            total_commute_minutes=float(total_minutes[row]),
            max_commute_diff_minutes=float(commute_diff[row]),
            monthly_fare=candidate.monthly_fare,
            generalized_monthly_cost=float(generalized_cost[row]),
            monthly_rent_savings=baseline_rent - candidate.monthly_rent
            if baseline_rent is not None
            else None,
        )
    return OptimizeResponse(baseline_monthly_rent=baseline_rent, **recommendations)
