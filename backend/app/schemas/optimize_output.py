"""Serialize an optimization result at the API display boundary."""

from ..db.release_reader import ReleaseSnapshot, RentUnit, TrafficVersions
from ..engine.optimizer import RankedCommunity
from ..engine.moving_baseline import compare_home
from ..engine.rent_optimizer import RentOptimization, effective_constraints
from ..engine.interfaces import fare_fen_to_yuan
from ..services.geo import wgs84_to_gcj02
from .optimize import (
    Baseline, CommunityResult, CommuteDetail, Coverage, Freshness, OptimizeRequest,
    OptimizeResponse, ParetoResult, ResultMetadata, Scheme, Schemes,
)


def release_metadata(
    request: OptimizeRequest, snapshot: ReleaseSnapshot | None, unit: RentUnit | None,
    freshness: Freshness | None,
) -> ResultMetadata:
    versions = snapshot.traffic_versions(request.city) if snapshot else TrafficVersions()
    return ResultMetadata(
        city=request.city, layout=request.layout, rental_type=request.rental_type, price_type=request.price_type,
        release_id=snapshot.release_id if snapshot else "debug",
        rent_version=unit.rent_version if unit else "debug",
        metro_version=versions.metro, fare_version=versions.fare, access_version=versions.access,
        algorithm_version=snapshot.algorithm_version if snapshot else "wp3",
        observed_from=unit.observed_from if unit else None, observed_to=unit.observed_to if unit else None,
        published_at=unit.published_at if unit else None, freshness=freshness,
        coverage=unit.coverage if unit else Coverage(), optimality_scope="released_verified_routes",
        coverage_metro_version=unit.coverage_metro_version if unit else None,
    )


def _scheme(request: OptimizeRequest, row: RankedCommunity, baseline: Baseline) -> Scheme:
    home = row.candidate
    community = CommunityResult(
        id=home.id, name=home.name, district=home.district, point=wgs84_to_gcj02(home.point),
        rent_median=home.rent, rent_p25=home.rent_p25, rent_p75=home.rent_p75,
        independent_sample_count=home.independent_sample_count,
        observed_from=home.observed_from, observed_to=home.observed_to, confidence=home.confidence,
    )
    commutes = [
        CommuteDetail(
            workplace_id=work.workplace_id, route_id=route.route_id, mode=route.mode,
            one_way_minutes=route.minutes, home_walk_minutes=route.home_walk_minutes,
            work_walk_minutes=route.work_walk_minutes, one_way_fare=fare_fen_to_yuan(route.fare.fare_fen),
            monthly_fare=fare_fen_to_yuan(
                None if route.fare.fare_fen is None else 2 * work.commuting_days_per_month * route.fare.fare_fen
            ),
            estimate_status=route.estimate_status, fare_status=route.fare.status,
            fare_order_verified=route.fare_order_verified, board_station_id=route.board_station_id,
            alight_station_id=route.alight_station_id,
        )
        for work, route in zip(request.ordered_workplaces, row.routes, strict=True)
    ]

    comparison = compare_home(request, row, baseline)
    return Scheme(
        community=community, commute_by_workplace=commutes, total_commute_minutes=row.total_minutes,
        commute_gap_minutes=row.gap_minutes, monthly_cash_cost=row.cash_cost, monthly_time_cost=row.time_cost,
        generalized_monthly_cost=row.generalized_cost, comparison=comparison,
    )


def render_optimize(
    request: OptimizeRequest, result: RentOptimization, metadata: ResultMetadata, *, debug: bool,
) -> OptimizeResponse:
    search = result.search
    evaluation = search.evaluation
    attempted = int(evaluation.attempted.sum())
    failed = int(evaluation.failed.sum())
    feasible = int(evaluation.feasible.sum())
    unverified = int(evaluation.unverified_walk.sum())
    warnings = set(evaluation.warnings)
    if unverified:
        warnings.add("DIRECT_WALK_UNVERIFIED")
    if debug:
        warnings.add("DEBUG_CANDIDATES")
    if failed:
        warnings.add("ROUTING_INCOMPLETE")
    if metadata.freshness == "warning":
        warnings.add("RENT_FRESHNESS_WARNING")

    if not result.cohort:
        status, reason = "INSUFFICIENT_DATA", "NO_QUALIFIED_COMMUNITIES"
    elif failed and failed == attempted:
        status, reason = "ROUTING_UNAVAILABLE", "NO_ROUTE_EVALUATIONS"
    elif failed:
        status, reason = "PARTIAL_ROUTING", "SOME_ROUTES_FAILED"
    elif not feasible:
        status, reason = "NO_FEASIBLE", "HARD_CONSTRAINTS"
    else:
        status, reason = "OK", None
    metadata = metadata.model_copy(update={
        "optimality_scope": "verified_subset" if failed or unverified or debug else "released_verified_routes",
        "eligible_count": len(result.cohort), "safely_excluded_count": len(result.cohort) - attempted,
        "evaluated_count": attempted - failed, "unreachable_count": int(evaluation.unreachable.sum()),
        "feasible_count": feasible, "routing_failed_count": failed,
        "unverified_direct_walk_count": unverified, "fare_complete_count": search.fare_complete_count,
        "warnings": sorted(warnings),
    })
    rendered = {
        name: _scheme(request, row, result.baseline) for name, row in search.schemes.items()
    }
    objectives = ["monthly_cash_cost", "total_commute_minutes"]
    if request.mode_type == "couple":
        objectives.append("commute_gap_minutes")
    return OptimizeResponse(
        status=status, reason_code=reason, effective_constraints=effective_constraints(request),
        metadata=metadata, baseline=result.baseline, schemes=Schemes(**rendered),
        pareto=ParetoResult(
            objectives=objectives, items=[_scheme(request, row, result.baseline) for row in search.pareto],
            total_nondominated=search.total_nondominated, truncated=search.total_nondominated > len(search.pareto),
            fare_complete_count=search.fare_complete_count,
            scope="complete_feasible_set" if not failed and search.fare_complete_count == feasible else "fee_complete_subset",
        ),
        time_rent_curve=search.current_curve, hypothetical_time_rent_curve=search.hypothetical_curve,
        diagnostics=search.diagnostics if status == "NO_FEASIBLE" else None,
        feasible_h3_cells=sorted({row.h3_cell for row, is_feasible in zip(result.cohort, evaluation.feasible, strict=True) if is_feasible}),
    )
