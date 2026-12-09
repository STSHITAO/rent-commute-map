import random

from backend.app.engine.optimizer import FullCohortOptimizer
from backend.tests.wp2_fixtures import TablePlanner, home, point, request_model, route, workplace


def at_threshold(curve, threshold):
    return next(step.min_rent for step in reversed(curve.steps) if step.threshold_minutes <= threshold)


def test_curve_matches_independent_search_at_every_threshold():
    rng = random.Random(182)
    target = point(12)
    cases = []
    for index in range(55):
        cases.append((
            home(f"id-{index}", rng.randrange(1000, 8300, 100), point(index / 10)),
            rng.randrange(5, 71), rng.randrange(3, 26),
        ))
    request = request_model(workplace(at=target, limit=55), max_monthly_rent=5200, max_home_walk_minutes=16)
    planner = TablePlanner({(row.point, target): route(minutes, walk=walk) for row, minutes, walk in cases})
    curve = FullCohortOptimizer(request, [row for row, _, _ in cases], planner, [target]).solve().current_curve
    for limit in range(56):
        assert at_threshold(curve, limit) == min((
            row.rent for row, minutes, walk in cases if minutes <= limit and walk <= 16 and row.rent <= 5200
        ), default=None)
    assert curve.steps[0].min_rent is None
    rents = [step.min_rent for step in curve.steps if step.min_rent is not None]
    assert rents == sorted(rents, reverse=True)
    assert len(planner.calls) == 1


def test_hypothetical_curve_recomputes_and_preserves_current_recommendation():
    target = point(5)
    close, far = home("close", 5000, point(1)), home("far", 3000, point(2))
    request = request_model(workplace(at=target, limit=25), hypothetical_curve_limit_minutes=40)
    planner = TablePlanner({(close.point, target): route(18), (far.point, target): route(35)})
    result = FullCohortOptimizer(request, [close, far], planner, [target]).solve(40)

    assert at_threshold(result.current_curve, 25) == 5000
    assert at_threshold(result.hypothetical_curve, 40) == 3000
    assert [personal for _, _, _, personal in planner.calls] == [25, 40]
    assert result.schemes["lowest_rent"].candidate.id == "close"
    assert request.workplaces[0].max_commute_minutes == 25


def test_empty_feasible_set_yields_null_step():
    request = request_model(workplace(limit=8))
    row = home("distant", 6000, point(3))
    planner = TablePlanner({(row.point, point()): route(30)})
    result = FullCohortOptimizer(request, [row], planner, [point()]).solve()
    assert [(step.threshold_minutes, step.min_rent) for step in result.current_curve.steps] == [(0, None)]


def test_hypothetical_curve_unlocks_a_real_company_station_pruned_by_current_limit():
    from backend.app.engine.interfaces import DirectWalkResult
    from backend.app.engine.metro_provider import MetroProvider
    from backend.tests.wp2_fixtures import city_config, network

    target = point(9)
    expensive = home("near", 5200, point(8.8))
    cheap = home("rail", 2600, point(0))

    class VerifiedWalk:
        def check_direct_walk(self, origin, destination):
            if origin == expensive.point:
                return DirectWalkResult("verified", 12, "walk-proof")
            return DirectWalkResult("unreachable")

    matrix = network([cheap.point, point(7.8)], {(0, 1): 6})
    provider = MetroProvider(matrix, city_config(), walk_verifier=VerifiedWalk())
    request = request_model(workplace(at=target, limit=17), hypothetical_curve_limit_minutes=35)
    search = FullCohortOptimizer(request, [expensive, cheap], provider, [target]).solve(35)
    assert search.schemes["lowest_rent"].candidate.id == expensive.id
    assert at_threshold(search.current_curve, 17) == 5200
    assert at_threshold(search.hypothetical_curve, 35) == 2600
