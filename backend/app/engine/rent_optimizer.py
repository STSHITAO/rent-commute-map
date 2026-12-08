"""Screen coarse rental cells, then reroute communities in the selected cells."""

from dataclasses import dataclass

import numpy as np

from ..db.rent_store import RentSnapshot, RoomType
from ..schemas.optimize import OptimizeRequest, OptimizeResponse, Recommendation, WGS84Location
from .interfaces import RoutingProvider
from .optimizer import (
    CandidateCommunity, baseline_rent, monthly_time_cost, rank_candidates, route_commutes,
    time_limits, workplace_midpoint,
)

TOP_GRID_COUNT = 32
ROOM_TYPES = {"1br": "1br", "2br": "2br", "3br": "3br", "一居": "1br", "两居": "2br", "二居": "2br", "三居": "3br"}


def resolve_room(layout: str) -> RoomType:
    return ROOM_TYPES[layout.lower()]


@dataclass(frozen=True)
class RentOptimization:
    result: OptimizeResponse
    midpoint: WGS84Location
    coarse_heatmap: list[dict]
    frontier: list[Recommendation]
    community_stats: dict[str, dict]


def _candidate(row: dict, request: OptimizeRequest) -> CandidateCommunity:
    return CandidateCommunity(
        id=row["community_id"], name=row["name"], latitude=row["lat"], longitude=row["lng"],
        layout=request.layout, monthly_rent=row["rent_median"], monthly_fare=0,
    )


def optimize_rents(
    request: OptimizeRequest, snapshot: RentSnapshot | None, routing: RoutingProvider,
    *, top_grid_count: int = TOP_GRID_COUNT,
) -> RentOptimization:
    if top_grid_count < 1:
        raise ValueError("At least one coarse grid must be selected.")
    longitude, latitude = workplace_midpoint(request)
    midpoint = WGS84Location(latitude=latitude, longitude=longitude)
    if snapshot is None:
        return RentOptimization(OptimizeResponse(baseline_monthly_rent=None), midpoint, [], [], {})

    grids = snapshot.grids()
    baseline = baseline_rent(request, [_candidate(row, request) for row in snapshot.communities()])
    minutes = route_commutes(request, [(row["center_lng"], row["center_lat"]) for row in grids], routing)
    totals = minutes.sum(axis=1)
    limits = time_limits(request)
    rents = np.array([row["rent_median"] for row in grids])
    violation = (
        (np.maximum(minutes - limits, 0) / np.maximum(limits, 1)).sum(axis=1)
        + np.maximum(totals - request.max_total_commute_minutes, 0) / max(1, request.max_total_commute_minutes)
        + np.maximum(rents - request.max_monthly_rent, 0) / max(1, request.max_monthly_rent)
    )
    # Coarse feasibility guides the shortlist. Fine ranking reapplies all hard constraints.
    finite = np.isfinite(totals)
    approx_cost = np.full(totals.shape, np.inf)
    approx_cost[finite] = rents[finite] + monthly_time_cost(request, minutes[finite])
    ranked = sorted(range(len(grids)), key=lambda index: (
        violation[index], approx_cost[index], grids[index]["h3_cell"],
    ))
    shortlist = [grids[index]["h3_cell"] for index in ranked[:top_grid_count]]
    candidates = snapshot.communities(shortlist)
    result, frontier = rank_candidates(
        request, [_candidate(row, request) for row in candidates], routing, baseline, frontier_limit=10,
    )

    heatmap = [{
        **grid,
        "total_commute_minutes": float(totals[index]) if finite[index] else None,
        "monthly_rent_savings": None if baseline is None else baseline - grid["rent_median"],
        "feasible": bool(violation[index] == 0),
    } for index, grid in enumerate(grids)]
    return RentOptimization(
        result, midpoint, heatmap, frontier, {row["community_id"]: row for row in candidates},
    )
