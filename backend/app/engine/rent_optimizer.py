"""Coordinate full-cohort optimization and rental-unit eligibility."""

from dataclasses import dataclass
from typing import Sequence

from ..config.city_config import CityConfig
from ..db.release_reader import RentUnit
from ..schemas.optimize import (
    Baseline, EffectiveConstraints, OptimizeRequest,
)
from ..services.geo import Point
from .interfaces import MetroPlanner
from .moving_baseline import current_baseline, theoretical_rent
from .optimizer import CandidateCommunity, FullCohortOptimizer, SearchResult


def matches_request(unit: RentUnit, request: OptimizeRequest) -> bool:
    return (unit.city, unit.layout, unit.rental_type, unit.price_type) == (
        request.city, request.layout, request.rental_type, request.price_type,
    )


def effective_constraints(request: OptimizeRequest) -> EffectiveConstraints:
    return EffectiveConstraints(
        max_monthly_rent=request.max_monthly_rent,
        max_commute_minutes={work.workplace_id: work.max_commute_minutes for work in request.ordered_workplaces},
        max_total_commute_minutes=request.max_total_commute_minutes,
        max_home_walk_minutes=request.max_home_walk_minutes,
        no_increase_total_commute=bool(request.moving and request.moving.no_increase_total_commute),
        no_increase_each_commute=bool(request.moving and request.moving.no_increase_each_commute),
    )


@dataclass(frozen=True, slots=True)
class RentOptimization:
    cohort: tuple[CandidateCommunity, ...]
    baseline: Baseline
    search: SearchResult


def qualified_candidates(
    config: CityConfig, candidates: Sequence[CandidateCommunity], *, debug: bool = False,
) -> tuple[CandidateCommunity, ...]:
    return tuple(
        row for row in candidates
        if (debug or (row.confidence == "qualified" and row.independent_sample_count >= 6))
        and config.contains_point(row.point)
    )


def optimize_rents(
    request: OptimizeRequest, config: CityConfig, candidates: Sequence[CandidateCommunity],
    routing: MetroPlanner, works: Sequence[Point], *, debug: bool = False,
) -> RentOptimization:
    cohort = qualified_candidates(config, candidates, debug=debug)
    baseline = Baseline(
        theoretical_rent=None if debug else theoretical_rent(request, config, cohort, works),
        current_home=current_baseline(request, config, routing, works),
    )
    search = FullCohortOptimizer(
        request, cohort, routing, works, current=baseline.current_home,
    ).solve(request.hypothetical_curve_limit_minutes)
    return RentOptimization(cohort, baseline, search)
