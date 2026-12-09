import numpy as np
import pytest

from backend.app.engine.optimizer import pareto_frontier
from backend.app.engine.rent_optimizer import optimize_rents
from backend.app.schemas.optimize_output import release_metadata, render_optimize
from backend.tests.wp2_fixtures import TablePlanner, city_config, home, point, request_model, route, workplace


def test_non_dominated_equal_points_and_empty_data():
    objectives = np.array([[6, 5, 3], [4, 6, 3], [5, 6, 3], [5, 5, 2], [5, 5, 2], [6, 4, 3]])
    np.testing.assert_array_equal(pareto_frontier(objectives), [1, 3, 4, 5])
    assert pareto_frontier(np.empty((0, 2))).size == 0


def test_theoretical_baseline_has_rent_and_no_simulated_commute():
    city = city_config()
    at = point()
    request = request_model(workplace(at=at), max_monthly_rent=2500)
    homes = [
        home("near-one", 5000, point(.1)),
        home("near-two", 6000, point(.4)),
        home("radius-two", 7000, point(2.5)),
        home("far", 2000, point(4)),
    ]
    planner = TablePlanner({(homes[-1].point, at): route(25)})
    result = optimize_rents(request, city, homes, planner, [at])
    compiled = render_optimize(request, result, release_metadata(request, None, None, None), debug=False)
    theoretical = compiled.baseline.theoretical_rent
    assert (theoretical.radius_km, theoretical.rent_median, theoretical.qualified_communities) == (3, 6000, 3)
    assert compiled.schemes.lowest_rent.comparison.theoretical_rent_difference == 4000
    comparison = compiled.schemes.lowest_rent.comparison
    assert comparison.commute_changes_by_workplace == {}
    assert comparison.monthly_cash_net_saving is None and comparison.payback_months is None


def test_current_actual_moving_limit_remains_hard_in_hypothetical_scenario():
    at = point()
    request = request_model(
        workplace(at=at, limit=20), hypothetical_curve_limit_minutes=40,
        moving={
            "current_monthly_rent": 5000, "current_actual_commutes": [{"workplace_id": "A", "one_way_minutes": 23}],
            "no_increase_each_commute": True,
        },
    )
    row = home("near", 2000, point(.5))
    planner = TablePlanner({(row.point, at): route(24)})
    result = optimize_rents(request, city_config(), [row], planner, [at]).search
    assert result.current_curve.steps[-1].min_rent is None
    assert result.hypothetical_curve.steps[-1].min_rent is None
    assert not result.diagnostics.single_dimension_unlocks


@pytest.mark.parametrize("old", [-1, float("inf"), float("nan")])
def test_broken_routing_values_are_failures(old):
    at = point()
    req = request_model(workplace(at=at))
    row = home("near", 2000, point(.5))
    planner = TablePlanner({(row.point, at): route(old)})
    result = optimize_rents(req, city_config(), [row], planner, [at])
    compiled = render_optimize(req, result, release_metadata(req, None, None, None), debug=False)
    assert compiled.status == "ROUTING_UNAVAILABLE"
