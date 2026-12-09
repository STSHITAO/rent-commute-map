"""Rental reference and independently sourced current-home and moving figures."""

from __future__ import annotations

from decimal import Decimal
from math import inf, isfinite
from typing import TYPE_CHECKING, Sequence

import numpy as np

from ..config.city_config import CityConfig
from ..schemas.optimize import Comparison, Baseline, CurrentBaseline, CurrentCommute, OptimizeRequest, TheoreticalRent
from ..services.geo import Point, distances_km
from .interfaces import MetroPlanner, RoutingUnavailable, fare_fen_to_yuan

if TYPE_CHECKING:
    from .optimizer import CandidateCommunity, RankedCommunity


class MovingBaselineRequired(ValueError):
    """A requested moving constraint requires known current commute times."""


def theoretical_rent(
    request: OptimizeRequest, config: CityConfig,
    candidates: Sequence[CandidateCommunity], works: Sequence[Point],
) -> TheoreticalRent | None:
    if len(works) == 1:
        point = works[0]
    else:
        first, second = works
        delta = (second.lng - first.lng + 180) % 360 - 180
        point = Point(lat=(first.lat + second.lat) / 2, lng=(first.lng + delta / 2 + 180) % 360 - 180)
    distances = distances_km(point, [candidate.point for candidate in candidates])
    for radius in (1, 3):
        nearby = [candidates[index] for index in np.flatnonzero(distances <= radius)]
        if len(nearby) >= config.baseline.min_qualified_communities:
            return TheoreticalRent(
                kind="workplace_area" if len(works) == 1 else "geometric_midpoint_area",
                radius_km=radius, qualified_communities=len(nearby),
                independent_sample_count=sum(row.independent_sample_count for row in nearby),
                observed_from=min((row.observed_from for row in nearby if row.observed_from), default=None),
                observed_to=max((row.observed_to for row in nearby if row.observed_to), default=None),
                rent_median=float(np.median([row.rent for row in nearby])),
                layout=request.layout, rental_type=request.rental_type, price_type=request.price_type,
            )
    return None


def current_baseline(
    request: OptimizeRequest, config: CityConfig, routing: MetroPlanner, works: Sequence[Point],
) -> CurrentBaseline | None:
    moving = request.moving
    if moving is None:
        return None
    home = moving.current_home.as_wgs84() if moving.current_home else None
    can_model = home is not None and config.contains_point(home)
    actuals = {entry.workplace_id: entry for entry in moving.current_actual_commutes}
    commutes = []
    for work, destination in zip(request.ordered_workplaces, works, strict=True):
        actual = actuals.get(work.workplace_id)
        time = actual.one_way_minutes if actual else None
        fare = actual.monthly_fare if actual else None
        time_source = "user_actual" if time is not None else None
        fare_source = "user_actual" if fare is not None else None
        if can_model and (time is None or fare is None):
            try:
                result, = routing.evaluate_many(
                    [home], destination, max_home_walk_minutes=inf, max_commute_minutes=inf, safe_pruning=False,
                )
            except RoutingUnavailable:
                result = None
            if result and result.status == "ok" and result.route:
                route = result.route
                if time is None:
                    time, time_source = route.minutes, "model_estimated"
                if fare is None and route.fare.fare_fen is not None:
                    fare = fare_fen_to_yuan(2 * work.commuting_days_per_month * route.fare.fare_fen)
                    fare_source = "model_estimated"
        commutes.append(CurrentCommute(
            workplace_id=work.workplace_id, one_way_minutes=time, monthly_fare=fare,
            time_source=time_source, fare_source=fare_source,
        ))
    return CurrentBaseline(monthly_rent=moving.current_monthly_rent, commutes=commutes)


def compare_home(request: OptimizeRequest, row: RankedCommunity, baseline: Baseline) -> Comparison:
    reference, current = baseline.theoretical_rent, baseline.current_home
    theory = reference.rent_median - row.candidate.rent if reference else None
    if current is None:
        return Comparison(theoretical_rent_difference=theory)
    moving = request.moving
    cost = moving.costs
    previous = {item.workplace_id: item for item in current.commutes}
    time_changes = {}
    previous_fares, new_fares_fen = [], []
    for work, route in zip(request.ordered_workplaces, row.routes, strict=True):
        prior = previous.get(work.workplace_id)
        time = prior.one_way_minutes if prior else None
        time_changes[work.workplace_id] = None if time is None else route.minutes - time
        previous_fares.append(prior.monthly_fare if prior else None)
        if route.fare.fare_fen is not None:
            new_fares_fen.append(2 * work.commuting_days_per_month * route.fare.fare_fen)
    rent_difference = None
    monthly = None
    if current.monthly_rent is not None:
        rent_delta = Decimal(str(current.monthly_rent)) - Decimal(str(row.candidate.rent))
        rent_difference = float(rent_delta)
        if None not in previous_fares and len(new_fares_fen) == len(previous_fares):
            fare_delta = sum(Decimal(str(fare)) for fare in previous_fares) - Decimal(sum(new_fares_fen)) / 100
            monthly = float(rent_delta + fare_delta)
    nonrefundable = None
    if cost:
        components = (
            cost.moving_fee, cost.agency_fee, cost.early_termination_penalty,
            cost.overlap_extra_cost, cost.other_nonrefundable_loss, cost.deposit_loss,
        )
        if None not in components:
            nonrefundable = sum(components)
    payback = gain = None
    if monthly is not None and monthly <= 0:
        status = "not_recoverable"
    elif monthly is None or nonrefundable is None:
        status = "insufficient_cost_data"
    else:
        status = "recoverable"
        payback = nonrefundable / monthly
        gain = moving.expected_stay_months * monthly - nonrefundable
    if any(value is not None and not isfinite(value) for value in (monthly, nonrefundable, payback, gain)):
        raise OverflowError("Moving costs exceed the representable range")
    return Comparison(
        theoretical_rent_difference=theory, actual_rent_difference=rent_difference,
        commute_changes_by_workplace=time_changes, monthly_cash_net_saving=monthly,
        one_time_nonrefundable_cost=nonrefundable, refundable_deposit=cost.refundable_deposit if cost else None,
        payback_months=payback, horizon_net_cash_gain=gain, payback_status=status,
    )
