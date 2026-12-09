import random

import pytest

from backend.app.engine.interfaces import FareQuote
from backend.app.engine.metro_provider import MetroProvider
from backend.app.services.geo import distance_km
from backend.tests.wp2_fixtures import city_config, network, point


def query(provider, start, end, home=15, personal=70, prune=True):
    return provider.evaluate_many(
        [start], end, max_home_walk_minutes=home, max_commute_minutes=personal, safe_pruning=prune,
    )[0]


def test_residential_and_workplace_fourth_nearest_are_fastest():
    start, end = point(0), point(12)
    points = [point(km) for km in (0, .2, .4, .6, 12, 12.2, 12.4, 12.6)]
    matrix = {(i, j): 35 for i in range(4) for j in range(4, 8)}
    matrix[3, 7] = 3
    provider = MetroProvider(network(points, matrix), city_config())
    result = query(provider, start, end)
    assert (result.route.board_station_id, result.route.alight_station_id) == ("S03", "S07")
    assert result.route.minutes < 35


def test_company_farther_than_15_minutes_warns_but_is_still_routed():
    start, end = point(0), point(9.2)
    provider = MetroProvider(network([start, point(8)], {(0, 1): 10}), city_config())
    valid = query(provider, start, end, home=10, personal=40)
    assert valid.status == "ok"
    assert "WORKPLACE_WALK_OVER_15_MINUTES" in valid.warnings
    assert valid.route.work_walk_minutes > 15
    assert valid.route.minutes == pytest.approx(13 + distance_km(end, point(8)) * 1.3 * 60 / 4.5)


def test_safe_pruning_matches_full_station_scan_for_120_queries():
    rng = random.Random(9101)
    stations = [point(i * 1.5) for i in range(15)]
    matrix = {(i, j): rng.uniform(1, 25) for i in range(15) for j in range(15) if i != j and rng.random() < .75}
    provider = MetroProvider(network(stations, matrix), city_config())
    for _ in range(120):
        start, end = point(rng.uniform(0, 22)), point(rng.uniform(0, 22))
        residential, personal = rng.uniform(10, 25), rng.uniform(2, 65)
        assert query(provider, start, end, residential, personal, True) == query(
            provider, start, end, residential, personal, False,
        )


def test_route_tie_uses_fare_only_when_every_tied_fare_is_known():
    class Fares:
        def __init__(self, a, b):
            self.values = {"S01": a, "S02": b, "S03": 100}

        def lookup_fare(self, board_station_id, alight_station_id, fare_scope_id):
            assert fare_scope_id == "unresolved"
            value = self.values[alight_station_id]
            return FareQuote(value, "verified" if value is not None else "unknown")

    start, end = point(0), point(10)
    graph = network([start, end, end, end], {(0, 1): 12, (0, 2): 12, (0, 3): 14})
    known = query(MetroProvider(graph, city_config(), fare_provider=Fares(500, 250)), start, end)
    assert known.route.alight_station_id == "S02"
    assert known.route.fare.fare_fen == 250
    assert known.route.fare_order_verified
    unknown = query(MetroProvider(graph, city_config(), fare_provider=Fares(500, None)), start, end)
    assert unknown.route.alight_station_id == "S01"
    assert not unknown.route.fare_order_verified
