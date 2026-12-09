"""Full-cohort optimization for a fixed fastest-valid route strategy."""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from math import inf, isfinite

import numpy as np
from numpy.typing import NDArray

from ..schemas.optimize import ConstraintChange, CurrentBaseline, CurveStep, Diagnostic, Diagnostics, OptimizeRequest, TimeRentCurve
from ..services.geo import Point
from .interfaces import MetroPlanner, RouteOption, RouteResult, RoutingUnavailable
from .moving_baseline import MovingBaselineRequired


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateCommunity:
    id: str
    name: str
    district: str
    point: Point
    rent: float
    h3_cell: str
    rent_p25: float | None = None
    rent_p75: float | None = None
    independent_sample_count: int = 0
    observed_from: date | None = None
    observed_to: date | None = None
    confidence: str = "qualified"

    def __post_init__(self):
        if not isfinite(self.rent) or self.rent < 0:
            raise ValueError("Invalid candidate rent")


@dataclass(frozen=True, slots=True)
class Limits:
    budget: float
    personal: tuple[float, ...]
    total: float | None
    home_walk: float

    @classmethod
    def from_request(cls, request: OptimizeRequest):
        return cls(
            request.max_monthly_rent, tuple(work.max_commute_minutes for work in request.ordered_workplaces),
            request.max_total_commute_minutes, request.max_home_walk_minutes,
        )


@dataclass(slots=True)
class Evaluation:
    attempted: NDArray[np.bool_]
    failed: NDArray[np.bool_]
    unreachable: NDArray[np.bool_]
    feasible: NDArray[np.bool_]
    unverified_walk: NDArray[np.bool_]
    minutes: NDArray[np.float64]
    totals: NDArray[np.float64]
    routes: dict[int, tuple[RouteOption, ...]]
    warnings: set[str]


@dataclass(frozen=True, slots=True)
class RankedCommunity:
    candidate: CandidateCommunity
    routes: tuple[RouteOption, ...]
    total_minutes: float
    gap_minutes: float | None
    cash_cost: float | None
    time_cost: float
    generalized_cost: float | None
    fare_complete: bool


@dataclass(slots=True)
class SearchResult:
    evaluation: Evaluation
    schemes: dict[str, RankedCommunity] = field(default_factory=dict)
    pareto: list[RankedCommunity] = field(default_factory=list)
    total_nondominated: int = 0
    fare_complete_count: int = 0
    current_curve: TimeRentCurve | None = None
    hypothetical_curve: TimeRentCurve | None = None
    diagnostics: Diagnostics | None = None


class FullCohortOptimizer:
    def __init__(
        self, request: OptimizeRequest, candidates: Sequence[CandidateCommunity],
        routing: MetroPlanner, work_points: Sequence[Point], *, current: CurrentBaseline | None = None,
    ):
        if len({row.id for row in candidates}) != len(candidates):
            raise ValueError("Candidate IDs must be unique within a rent unit")
        self.works = request.ordered_workplaces
        if len(work_points) != len(self.works):
            raise ValueError("Expected one WGS-84 point per workplace")
        self.work_points = work_points
        self.candidates = candidates
        self.rents = np.fromiter((home.rent for home in candidates), dtype=float, count=len(candidates))
        self.routing = routing
        self.limits = Limits.from_request(request)
        self.moving_individual_caps = np.full(len(self.works), inf)
        self.moving_total_cap = inf
        moving = request.moving
        if moving and (moving.no_increase_each_commute or moving.no_increase_total_commute):
            entries = current.commutes if current is not None else moving.current_actual_commutes
            actual = {item.workplace_id: item.one_way_minutes for item in entries}
            if any(actual.get(work.workplace_id) is None for work in self.works):
                raise MovingBaselineRequired("MOVING_BASELINE_REQUIRED")
            times = np.array([actual[work.workplace_id] for work in self.works])
            if moving.no_increase_each_commute:
                self.moving_individual_caps = times
            if moving.no_increase_total_commute:
                self.moving_total_cap = float(times.sum())

    def evaluate(self, limits: Limits) -> Evaluation:
        attempted = self.rents <= limits.budget
        rows = np.flatnonzero(attempted)
        shape = (len(self.candidates), len(self.works))
        times = np.full(shape, inf)
        failed = np.zeros(len(self.candidates), dtype=bool)
        unverified = failed.copy()
        warnings = set()
        routes = {}
        effective_personal = np.minimum(limits.personal, self.moving_individual_caps)
        homes = [self.candidates[index].point for index in rows]
        columns = []
        for work, point, personal in zip(self.works, self.work_points, effective_personal, strict=True):
            if not homes:
                break
            try:
                results = self.routing.evaluate_many(
                    homes, point, max_home_walk_minutes=limits.home_walk, max_commute_minutes=float(personal),
                )
                if len(results) != len(homes):
                    raise RoutingUnavailable("Incomplete route vector")
            except RoutingUnavailable:
                results = [RouteResult("failed")] * len(homes)
            warnings.update(f"{work.workplace_id}:{code}" for result in results for code in result.warnings)
            columns.append(results)

        for row, results in zip(rows, zip(*columns)):
            failed[row] = any(result.status == "failed" for result in results)
            unverified[row] = any(result.unverified_direct_walk for result in results)
            if failed[row] or any(result.status != "ok" or result.route is None for result in results):
                continue
            plans = tuple(result.route for result in results)
            if any(
                not isfinite(route.minutes) or not isfinite(route.home_walk_minutes)
                or not isfinite(route.work_walk_minutes)
                or min(route.minutes, route.home_walk_minutes, route.work_walk_minutes) < 0
                for route in plans
            ):
                failed[row] = True
                continue
            if any(
                route.home_walk_minutes > limits.home_walk
                or (route.mode == "direct_walk" and (route.minutes > limits.home_walk or route.estimate_status != "verified"))
                for route in plans
            ):
                continue
            routes[int(row)] = plans
            times[row] = [route.minutes for route in plans]

        totals = times.sum(axis=1)
        routed = np.isfinite(times).all(axis=1)
        cap = min(limits.total if limits.total is not None else inf, self.moving_total_cap)
        feasible = attempted & routed & (times <= effective_personal).all(axis=1) & (totals <= cap)
        return Evaluation(attempted, failed, attempted & ~routed & ~failed, feasible, unverified, times, totals, routes, warnings)

    def solve(self, hypothetical: float | None = None) -> SearchResult:
        evaluation = self.evaluate(self.limits)
        result = SearchResult(evaluation)
        rows = [self._ranked(int(index), evaluation) for index in np.flatnonzero(evaluation.feasible)]
        if rows:
            self._select(rows, result)
        if len(self.works) == 1 and not evaluation.failed.any():
            result.current_curve = self._curve("current", self.limits, evaluation)
            if hypothetical is not None:
                expanded = replace(self.limits, personal=(hypothetical,))
                recalculated = self.evaluate(expanded)
                if recalculated.failed.any():
                    evaluation.warnings.add("HYPOTHETICAL_CURVE_INCOMPLETE")
                else:
                    result.hypothetical_curve = self._curve("hypothetical", expanded, recalculated)
        if not rows and not evaluation.failed.any():
            result.diagnostics = self._diagnose()
        return result

    def _ranked(self, row: int, evaluation: Evaluation) -> RankedCommunity:
        candidate = self.candidates[row]
        routes = evaluation.routes[row]
        total = float(evaluation.totals[row])
        gap = abs(routes[0].minutes - routes[1].minutes) if len(routes) == 2 else None
        monthly_fares = [
            None if route.fare.fare_fen is None else 2 * work.commuting_days_per_month * route.fare.fare_fen
            for work, route in zip(self.works, routes, strict=True)
        ]
        cash = candidate.rent + sum(monthly_fares) / 100 if None not in monthly_fares else None
        weighted_time = sum(
            (2 * work.commuting_days_per_month * route.minutes / 60) * work.time_value_yuan_per_hour
            for work, route in zip(self.works, routes, strict=True)
        )
        generalized = None if cash is None else cash + weighted_time
        if not isfinite(weighted_time) or (generalized is not None and not isfinite(generalized)):
            raise OverflowError("Costs exceed the representable range")
        fare_complete = cash is not None and all(route.fare_order_verified for route in routes)
        return RankedCommunity(candidate, routes, total, gap, cash, weighted_time, generalized, fare_complete)

    def _select(self, rows: list[RankedCommunity], result: SearchResult) -> None:
        def cash(row: RankedCommunity) -> float:
            return inf if row.cash_cost is None else row.cash_cost

        def cost_key(row: RankedCommunity):
            return row.generalized_cost, row.total_minutes, row.candidate.rent, row.candidate.id

        lowest = min(rows, key=lambda row: (row.candidate.rent, row.total_minutes, cash(row), row.candidate.id))
        shortest = min(rows, key=lambda row: (row.total_minutes, row.candidate.rent, cash(row), row.candidate.id))
        result.schemes.update(lowest_rent=lowest, shortest_commute=shortest)
        if len(self.works) == 2:
            result.schemes["most_balanced"] = min(
                rows, key=lambda row: (row.gap_minutes, row.total_minutes, row.candidate.rent, row.candidate.id),
            )
        complete = [row for row in rows if row.fare_complete]
        result.fare_complete_count = len(complete)
        if len(complete) == len(rows) and not result.evaluation.failed.any():
            result.schemes["best_value"] = min(complete, key=cost_key)
        if len(complete) < len(rows):
            result.evaluation.warnings.add("INCOMPLETE_FARE_COVERAGE")
        if any(
            row.cash_cost is None and any(
                row.candidate.rent == winner.candidate.rent and row.total_minutes == winner.total_minutes
                and row.candidate.id != winner.candidate.id for winner in (lowest, shortest)
            )
            for row in rows
        ):
            result.evaluation.warnings.add("CASH_TIE_INCOMPLETE")
        if any(not route.fare_order_verified for row in rows for route in row.routes):
            result.evaluation.warnings.add("ROUTE_FARE_TIE_INCOMPLETE")

        if complete:
            objectives = np.array([
                [row.cash_cost, row.total_minutes] + ([row.gap_minutes] if len(self.works) == 2 else [])
                for row in complete
            ])
            frontier = [complete[index] for index in pareto_frontier(objectives)]
            result.total_nondominated = len(frontier)
            result.pareto = sorted(frontier, key=cost_key)[:20]

    def _curve(self, kind, limits: Limits, evaluation: Evaluation) -> TimeRentCurve:
        indices = sorted(np.flatnonzero(evaluation.feasible), key=lambda index: (
            evaluation.totals[index], self.rents[index], self.candidates[index].id,
        ))
        steps = [CurveStep(threshold_minutes=0, min_rent=None, community_id=None)]
        best = inf
        for index in indices:
            if self.rents[index] >= best:
                continue
            best = float(self.rents[index])
            step = CurveStep(
                threshold_minutes=float(evaluation.totals[index]), min_rent=best,
                community_id=self.candidates[index].id,
            )
            if step.threshold_minutes == steps[-1].threshold_minutes:
                steps[-1] = step
            else:
                steps.append(step)
        return TimeRentCurve(kind=kind, limit_minutes=limits.personal[0], steps=steps)

    def _diagnose(self) -> Diagnostics:
        base = self.limits
        alternatives = []
        if len(self.rents) and (maximum := float(self.rents.max())) > base.budget:
            self._suggest(alternatives, "budget", base.budget, replace(base, budget=maximum))
        for index, work in enumerate(self.works):
            wider = self._person_limit(base, index, inf)
            if base.personal[index] < self.moving_individual_caps[index]:
                self._suggest(alternatives, "person_time", base.personal[index], wider, index)
        if base.total is not None:
            self._suggest(alternatives, "total_time", base.total, replace(base, total=None))
        if base.home_walk < 25:
            self._suggest(alternatives, "home_walk", base.home_walk, replace(base, home_walk=25))
        return Diagnostics(single_dimension_unlocks=bool(alternatives), alternatives=alternatives)

    @staticmethod
    def _person_limit(limits: Limits, index: int, value: float) -> Limits:
        personal = list(limits.personal)
        personal[index] = value
        return replace(limits, personal=tuple(personal))

    def _suggest(self, output: list[Diagnostic], field, old: float, wide: Limits, index: int | None = None):
        probe = self.evaluate(wide)
        winners = np.flatnonzero(probe.feasible)
        if not len(winners) or probe.failed.any():
            return
        if field == "budget":
            new = float(self.rents[winners].min())
            proposal = replace(self.limits, budget=new)
        elif field == "person_time":
            new = float(probe.minutes[winners, index].min())
            proposal = self._person_limit(self.limits, index, new)
        elif field == "total_time":
            new = float(probe.totals[winners].min())
            proposal = replace(self.limits, total=new)
        else:
            new = min(
                max(
                    route.minutes if route.mode == "direct_walk" else route.home_walk_minutes
                    for route in probe.routes[int(row)]
                )
                for row in winners
            )
            proposal = replace(self.limits, home_walk=new)
        if new <= old:
            return
        confirmed = self.evaluate(proposal)
        count = int(confirmed.feasible.sum())
        if count and not confirmed.failed.any():
            output.append(Diagnostic(
                changes=[ConstraintChange(
                    field=field, old_value=old, new_value=new,
                    workplace_id=None if index is None else self.works[index].workplace_id,
                )],
                verified=True, newly_feasible_count=count, recomputed_scope="full_qualified_cohort",
            ))


def pareto_frontier(objectives: NDArray[np.float64]) -> NDArray[np.intp]:
    """Indices of the nondominated rows in a two- or three-objective minimization."""
    retained = []
    for index in np.lexsort(objectives.T[::-1]):
        earlier = objectives[retained]
        target = objectives[index]
        if not ((earlier <= target).all(axis=1) & (earlier < target).any(axis=1)).any():
            retained.append(int(index))
    return np.array(retained, dtype=np.intp)
