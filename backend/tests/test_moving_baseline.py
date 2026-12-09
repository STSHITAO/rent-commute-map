from dataclasses import asdict
from math import inf

import pytest

from backend.app.engine.moving_baseline import MovingBaselineRequired
from backend.app.engine.rent_optimizer import optimize_rents
from backend.app.schemas.optimize_output import release_metadata, render_optimize
from backend.tests.wp2_fixtures import TablePlanner, city_config, home, point, request_model, route, workplace


def pos(at):
    return {**asdict(at), "coord_type": "wgs84"}


def solve(request, rows, planner):
    search = optimize_rents(request, city_config(), rows, planner, [work.as_wgs84() for work in request.ordered_workplaces])
    return render_optimize(request, search, release_metadata(request, None, None, None), debug=False)


@pytest.mark.parametrize("third_km, expected", [(.8, 1), (2.4, 3), (3.6, None)])
def test_theoretical_reference_uses_minimum_sample_count_and_only_rent(third_km, expected):
    work = point()
    rows = [home("a", 4000, point(.2)), home("b", 5000, point(.4)), home("c", 6000, point(third_km))]
    result = solve(request_model(), rows, TablePlanner({(rows[0].point, work): route(12)}))
    baseline = result.baseline.theoretical_rent
    comparison = result.schemes.lowest_rent.comparison
    assert (baseline.radius_km if baseline else None) == expected
    assert comparison.theoretical_rent_difference == (1000 if expected else None)
    assert not comparison.commute_changes_by_workplace
    assert comparison.monthly_cash_net_saving is comparison.payback_status is None


def test_current_home_merges_actuals_by_person_and_metric_without_new_home_limits():
    a, b, current = point(), point(6), point(18)
    target = home("new", 3000, point(2))
    req = request_model(
        workplace("A", a, limit=20, days=20), workplace("B", b, limit=20, days=10),
        max_home_walk_minutes=10, max_monthly_rent=3000,
        moving={
            "current_home": pos(current), "current_monthly_rent": 5000,
            "current_actual_commutes": [{"workplace_id": "A", "one_way_minutes": 28},
                                       {"workplace_id": "B", "monthly_fare": 85}],
        },
    )
    planner = TablePlanner({
        (current, a): route(65, 400, walk=30), (current, b): route(48, 500, walk=35),
        (target.point, a): route(15, 300), (target.point, b): route(19, 250),
    })
    rendered = solve(req, [target], planner)
    commute_a, commute_b = rendered.baseline.current_home.commutes
    assert (commute_a.one_way_minutes, commute_a.monthly_fare, commute_a.time_source, commute_a.fare_source) == (
        28, 160, "user_actual", "model_estimated",
    )
    assert (commute_b.one_way_minutes, commute_b.monthly_fare, commute_b.time_source, commute_b.fare_source) == (
        48, 85, "model_estimated", "user_actual",
    )
    assert [call[2:] for call in planner.calls if call[0] == (current,)] == [(inf, inf), (inf, inf)]
    comparison = rendered.schemes.lowest_rent.comparison
    assert comparison.commute_changes_by_workplace == {"A": -13, "B": -29}
    assert comparison.monthly_cash_net_saving == 2075
    assert comparison.payback_status == "insufficient_cost_data"


@pytest.mark.parametrize("flag, result", [("no_increase_each_commute", "NO_FEASIBLE"), ("no_increase_total_commute", "OK")])
def test_current_estimate_applies_person_and_total_hard_limits_including_diagnostics(flag, result):
    a, b, current = point(), point(6), point(18)
    target = home("new", 2800, point(2))
    req = request_model(
        workplace("A", a), workplace("B", b),
        moving={"current_home": pos(current), flag: True},
    )
    planner = TablePlanner({
        (current, a): route(10), (current, b): route(30),
        (target.point, a): route(19), (target.point, b): route(20),
    })
    rendered = solve(req, [target], planner)
    assert rendered.status == result
    if result == "NO_FEASIBLE":
        assert not rendered.diagnostics.single_dimension_unlocks


def test_unknown_current_time_disallows_increase_constraint():
    req = request_model(moving={"current_home": pos(point(200)), "no_increase_each_commute": True})
    with pytest.raises(MovingBaselineRequired):
        solve(req, [home("new", 3000)], TablePlanner({}))


@pytest.mark.parametrize(
    "rent, fare, costs_known, expected",
    [(5000, 130, True, "recoverable"), (2800, 130, True, "not_recoverable"),
     (5000, None, True, "insufficient_cost_data"), (5000, 130, False, "insufficient_cost_data")],
)
def test_cash_payback_horizon_and_refundable_deposit(rent, fare, costs_known, expected):
    target = home("new", 3000, point(2))
    costs = {
        "moving_fee": 400, "agency_fee": 500, "early_termination_penalty": 100, "overlap_extra_cost": 200,
        "other_nonrefundable_loss": 0 if costs_known else None, "deposit_loss": 300, "refundable_deposit": 6000,
    }
    req = request_model(
        moving={
            "current_monthly_rent": rent, "costs": costs, "expected_stay_months": 6,
            "current_actual_commutes": [{"workplace_id": "A", "monthly_fare": fare}],
        },
    )
    result = solve(req, [target], TablePlanner({(target.point, point()): route(12, 250)}))
    cmp = result.schemes.lowest_rent.comparison
    assert cmp.actual_rent_difference == rent - 3000
    assert cmp.monthly_cash_net_saving == (None if fare is None else rent + fare - 3110)
    assert cmp.one_time_nonrefundable_cost == (1500 if costs_known else None)
    assert cmp.refundable_deposit == 6000
    assert cmp.payback_status == expected
    if expected == "recoverable":
        assert cmp.payback_months == pytest.approx(1500 / 2020)
        assert cmp.horizon_net_cash_gain == 10620
    else:
        assert cmp.payback_months is cmp.horizon_net_cash_gain is None
