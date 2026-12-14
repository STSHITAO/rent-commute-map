from dataclasses import asdict

import pytest

from backend.app.config.city_config import CityConfigRegistry
from backend.app.engine.fare_provider import FareMatrix, MatrixFareProvider
from backend.app.engine.metro_provider import MetroProvider
from backend.scripts.build_fare_matrix import build_fares
from backend.tests.wp2_fixtures import city_config, point
from backend.tests.wp3_fixtures import network_from_data, pattern, stop_map, topology


# Operator rule thresholds transcribed independently of the YAML and calculator.
BOUNDARIES = {
    "nanjing": ((4000, 200), (9000, 300), (14000, 400), (21000, 500), (28000, 600),
                (37000, 700), (48000, 800), (61000, 900)),
    "shanghai": ((4000, 300), (8000, 400), (12000, 500), (16000, 600), (23000, 700),
                 (30000, 800), (40000, 900), (50000, 1000)),
}
TAILS = {"nanjing": ((76000, 1000), (76001, 1100), (106001, 1300)),
         "shanghai": ((65000, 1100), (65001, 1200), (95001, 1400))}
CASES = [
    (city, boundary + offset, expected + (100 if offset == 1 else 0))
    for city, boundaries in BOUNDARIES.items() for boundary, expected in boundaries for offset in (-1, 0, 1)
] + [(city, distance, expected) for city, tail in TAILS.items() for distance, expected in tail]


def fare_input(city, *rows):
    return {"city": city, "schema_version": 1, "station_pairs": list(rows)}


def evidence(scope, kind="official_billed_distance", **payload):
    return {
        "board_station_id": "n:1", "alight_station_id": "n:2", "fare_scope_id": scope,
        "evidence_type": kind, "evidence_id": "offline-fixture", **payload,
    }


@pytest.mark.parametrize("city,distance,expected", CASES)
def test_official_rule_station_pair_fixtures(city, distance, expected):
    config = CityConfigRegistry.load()[city]
    scope = config.fare.covered_scope_ids[0]
    stations = ["n:1", "n:2"]
    artifact = build_fares(config, stations, fare_input(city, evidence(scope, billed_distance_m=distance)), "f3")
    matrix = FareMatrix(artifact, city, stations[::-1])
    provider = MatrixFareProvider(matrix)
    quote = provider.lookup_fare(*stations, scope)
    assert (quote.fare_fen, quote.status) == (expected, "official_rule")
    assert matrix.cells[(*stations, scope)].billed_distance_m == distance
    assert provider.lookup_fare(*stations[::-1], scope).fare_fen is None


@pytest.mark.parametrize("scope", ["maglev", "jinshan_railway", "airport_link", "later_suburban_rail", "unsupported", "multi:maglev|unresolved"])
def test_excluded_or_uncovered_distance_fare_keeps_null(scope):
    config = CityConfigRegistry.load()["shanghai"]
    stations = ["n:1", "n:2"]
    row = evidence(scope, billed_distance_m=3000)
    provider = MatrixFareProvider(FareMatrix(
        build_fares(config, stations, fare_input(config.city_id, row), "f3"), config.city_id, stations,
    ))
    assert asdict(provider.lookup_fare(*stations, scope)) == {
        "fare_fen": None, "status": "unknown", "evidence_id": None,
    }


def test_operator_pair_requires_evidence_and_excluded_operator_row_stays_unknown():
    config = CityConfigRegistry.load()["shanghai"]
    stations = ["n:1", "n:2"]
    rows = [evidence("regional", "operator_station_pair", fare_fen=700),
            evidence("maglev", "operator_station_pair", fare_fen=5000)]
    artifact = build_fares(config, stations, fare_input(config.city_id, *rows), "f3")
    matrix = FareMatrix(artifact, config.city_id, stations)
    assert MatrixFareProvider(matrix).lookup_fare(*stations, "regional").status == "verified"
    assert MatrixFareProvider(matrix).lookup_fare(*stations, "maglev").fare_fen is None
    with pytest.raises(ValueError, match="incompatible"):
        FareMatrix(artifact, config.city_id, ["n:1", "n:3"])
    rows[0]["evidence_id"] = None
    with pytest.raises(ValueError, match="Missing fare evidence"):
        build_fares(config, stations, fare_input(config.city_id, *rows), "f3")


@pytest.mark.parametrize(
    "tied, fares, expected_pattern, verified",
    [(False, (600, 200), "10", True), (True, (600, 200), "20", True),
     (True, (600, None), "10", False), (True, (None, 200), "10", False),
     (True, (600, 600), "10", True)],
)
def test_fastest_first_then_known_fares_and_stable_ties(tmp_path, tied, fares, expected_pattern, verified):
    artifact = topology(
        [pattern("10", "1", [1, 2]), pattern("20", "2", [1, 2] if tied else [1, 3, 2])],
        stop_map(point(), point(6), point(3, lat=30.02)), fare_scopes={"10": "first", "20": "second"},
    )
    network = network_from_data(tmp_path, artifact)
    stations = [station.station_id for station in network.stations]
    config = city_config()
    fares_input = [
        evidence(scope, "operator_station_pair", fare_fen=amount)
        for scope, amount in zip(["first", "second"], fares, strict=True) if amount is not None
    ]
    matrix = FareMatrix(build_fares(config, stations, fare_input(config.city_id, *fares_input), "f3"), config.city_id, stations)
    router = MetroProvider(network, config, fare_provider=MatrixFareProvider(matrix))
    result, = router.evaluate_many([point()], point(6), max_home_walk_minutes=10, max_commute_minutes=90)
    ride = next(segment for segment in result.route.segments if segment.kind == "ride")
    assert (ride.service_pattern_id, result.route.fare_order_verified) == (expected_pattern, verified)
    assert result.route.fare.fare_fen == fares[expected_pattern == "20"]
