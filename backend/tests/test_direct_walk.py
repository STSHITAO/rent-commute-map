import pytest

from backend.app.engine.interfaces import DirectWalkResult, fare_fen_to_yuan
from backend.app.engine.metro_provider import MetroProvider
from backend.app.engine.rent_optimizer import optimize_rents
from backend.app.schemas.optimize_output import release_metadata, render_optimize
from backend.tests.wp2_fixtures import city_config, home, network, point, request_model, workplace


class VerifiedWalk:
    def __init__(self, minutes):
        self.minutes = minutes

    def check_direct_walk(self, home, work):
        return DirectWalkResult("verified", self.minutes, "pedestrian-proof")


def test_verified_direct_walk_competes_as_a_real_zero_fare():
    start, end = point(0), point(.3)
    city = city_config()
    provider = MetroProvider(network([start, end], {(0, 1): 10}), city, walk_verifier=VerifiedWalk(8))
    row = home("home", 2000, start)
    request = request_model(workplace(at=end))
    result = optimize_rents(request, city, [row], provider, [end])
    rendered = render_optimize(request, result, release_metadata(request, None, None, None), debug=False)
    commute = rendered.schemes.best_value.commute_by_workplace[0]
    assert commute.mode == "direct_walk"
    assert commute.one_way_fare == commute.monthly_fare == 0
    assert commute.one_way_minutes == 8 and commute.estimate_status == "verified"
    assert commute.home_walk_minutes == 8 and commute.work_walk_minutes == 0
    assert fare_fen_to_yuan(None) is None


def test_same_station_diagonal_cannot_manufacture_rail_and_unverified_walk_counts():
    start, end = point(0), point(.1)
    provider = MetroProvider(network([start], {}), city_config())
    row = home("home", 2000, start)
    request = request_model(workplace(at=end))
    result = optimize_rents(request, city_config(), [row], provider, [end])
    rendered = render_optimize(request, result, release_metadata(request, None, None, None), debug=False)
    assert rendered.status == "NO_FEASIBLE"
    assert rendered.metadata.unverified_direct_walk_count == 1
    assert rendered.metadata.optimality_scope == "verified_subset"
    assert rendered.schemes.shortest_commute is None


@pytest.mark.parametrize("home_limit,personal_limit", [(10, 25), (25, 10)])
def test_direct_walk_cannot_exceed_either_hard_bound(home_limit, personal_limit):
    start, end = point(0), point(.1)
    provider = MetroProvider(network([start], {}), city_config(), walk_verifier=VerifiedWalk(11))
    result, = provider.evaluate_many(
        [start], end, max_home_walk_minutes=home_limit, max_commute_minutes=personal_limit,
    )
    assert result.route is None
    assert not result.unverified_direct_walk
