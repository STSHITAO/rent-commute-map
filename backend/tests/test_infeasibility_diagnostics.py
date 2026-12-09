from dataclasses import replace

import pytest

from backend.app.engine.interfaces import DirectWalkResult
from backend.app.engine.metro_provider import MetroProvider
from backend.app.engine.optimizer import FullCohortOptimizer
from backend.tests.wp2_fixtures import TablePlanner, city_config, home, network, point, request_model, route, workplace


@pytest.mark.parametrize("dimension", ["home_walk", "person_time", "verified_direct_walk"])
def test_relaxation_expands_real_metro_access_and_verifies_count(dimension):
    start, end = point(), point(9)
    row = home("home", 4000, start)
    city = city_config()
    if dimension == "home_walk":
        stations, edges, personal = [point(1.1), end], {(0, 1): 12}, 60
        expected = "home_walk"
        verifier = None
    elif dimension == "person_time":
        stations, edges, personal = [start, point(8)], {(0, 1): 12}, 12
        expected = "person_time"
        verifier = None
    else:
        end = point(.4)
        stations, edges, personal = [start], {}, 25
        expected = "home_walk"

        class Verifier:
            def check_direct_walk(self, home_point, work_point):
                return DirectWalkResult("verified", 18, "proof")

        verifier = Verifier()

    provider = MetroProvider(network(stations, edges), city, walk_verifier=verifier)
    request = request_model(workplace(at=end, limit=personal), max_home_walk_minutes=10)
    optimizer = FullCohortOptimizer(request, [row], provider, [end])
    result = optimizer.solve()
    assert not result.evaluation.feasible.any()
    found, = result.diagnostics.alternatives
    change, = found.changes
    assert found.verified and change.field == expected and found.newly_feasible_count == 1
    if expected == "home_walk":
        revised = replace(optimizer.limits, home_walk=change.new_value)
    else:
        revised = replace(optimizer.limits, personal=(change.new_value,))
    assert optimizer.evaluate(revised).feasible.sum() == found.newly_feasible_count
    assert optimizer.limits.home_walk == 10 and optimizer.limits.personal == (personal,)


def test_no_single_dimension_unlocks_and_unset_couple_total_has_no_diagnostic():
    offices = [point(4), point(7)]
    row = home("home", 5001, point(2))
    request = request_model(workplace("A", offices[0], 15), workplace("B", offices[1], 15), max_monthly_rent=5000)
    planner = TablePlanner({(row.point, office): route(25) for office in offices})
    result = FullCohortOptimizer(request, [row], planner, offices).solve()
    assert not result.diagnostics.single_dimension_unlocks
    assert result.diagnostics.alternatives == []
    assert request.max_total_commute_minutes is None


def test_enabled_total_limit_can_be_recomputed_without_changing_other_caps():
    offices = [point(4), point(7)]
    row = home("home", 4000, point(2))
    request = request_model(workplace("A", offices[0], 25), workplace("B", offices[1], 25), max_total_commute_minutes=45)
    planner = TablePlanner({(row.point, office): route(25) for office in offices})
    result = FullCohortOptimizer(request, [row], planner, offices).solve()
    change, = result.diagnostics.alternatives[0].changes
    assert (change.field, change.old_value, change.new_value) == ("total_time", 45, 50)
    assert result.diagnostics.alternatives[0].newly_feasible_count == 1
