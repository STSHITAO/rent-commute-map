from datetime import date

import pytest
from fastapi.testclient import TestClient

from backend.app.config.city_config import CityConfigRegistry
from backend.app.engine.interfaces import RouteResult
from backend.app.main import create_app
from backend.app.services.geo import wgs84_to_gcj02
from backend.tests.wp2_fixtures import (
    CITY, TODAY, SnapshotFixture, TablePlanner, city_config, home, point, request_body, route, workplace,
)


def application(rows=(), routes=None, *, debug=False, planner=True, observed_to=date(2026, 12, 8)):
    data = SnapshotFixture(tuple(rows), observed_to=observed_to)
    routing = TablePlanner(routes or {})
    app = create_app(
        registry=CityConfigRegistry({CITY: city_config()}), release_source=data,
        routing_factory=lambda config, release: routing if planner else None,
        clock=lambda config: TODAY, debug_allow_candidates=debug,
    )
    return app, routing


@pytest.mark.parametrize("updates", [
    {"mode_type": None}, {"mode_type": "couple"}, {"commute_mode": "driving"},
    {"workplaces": [workplace("A"), workplace("B")]}, {"max_total_commute_minutes": 0},
    {"max_home_walk_minutes": 9}, {"max_home_walk_minutes": 25.01},
    {"hypothetical_curve_limit_minutes": 22}, {"max_monthly_rent": "6000"},
    {"candidates": []}, {"city": "unknown_city"},
])
def test_api_strict_mode_and_production_schema_rejects_candidate_bypass(updates):
    app, _ = application()
    with TestClient(app) as client:
        result = client.post("/api/v1/optimize", json=request_body(**updates))
    assert result.status_code == 422
    assert result.json()["status"] == "INVALID_INPUT"
    assert result.headers["cache-control"] == "private, no-store"


def test_couple_total_default_off_and_gcj_ingress_with_no_docker_health():
    offices = (point(4), point(8))
    candidate = home("candidate", 3500, point(1))
    app, routing = application([candidate], {(candidate.point, office): route(48, 333) for office in offices})
    works = [workplace(uid, office) for uid, office in zip("AB", offices, strict=True)]
    shifted = wgs84_to_gcj02(offices[0])
    works[0].update(lat=shifted.gcj02_lat, lng=shifted.gcj02_lng, coord_type="gcj02")
    # Use a coordinate-tolerant fixture for the sub-meter inverse conversion.
    from types import MethodType
    calls = []
    def planner(self, homes, work, **kwargs):
        calls.append(work)
        assert abs(work.lng - offices[(len(calls) - 1) % 2].lng) < 1e-7
        return [route(48, 333) for _ in homes]

    routing.evaluate_many = MethodType(planner, routing)
    with TestClient(app) as client:
        health = client.get("/health")
        found = client.post("/api/v1/optimize", json=request_body(*works))
        explicit_off = client.post("/api/v1/optimize", json=request_body(*works, max_total_commute_minutes=None))

    assert health.status_code == 200 and health.json()["ready"]
    assert health.json()["cities"] == [{"city": CITY, "open_layouts": ["2br"], "rent_status": "available", "traffic_status": "available"}]
    assert found.status_code == explicit_off.status_code == 200
    payload = found.json()
    assert payload == explicit_off.json()
    assert payload["status"] == "OK" and payload["effective_constraints"]["max_total_commute_minutes"] is None
    scheme = payload["schemes"]["best_value"]
    assert scheme["total_commute_minutes"] == 96
    assert scheme["commute_by_workplace"][0]["one_way_fare"] == 3.33
    assert scheme["commute_by_workplace"][0]["monthly_fare"] == 146.52
    assert "gcj02_lat" in scheme["community"]["point"]
    assert payload["time_rent_curve"] is None


def test_status_distinguishes_outside_empty_partial_and_routing_down():
    target = point()
    a, b = home("a", 3000, point(1)), home("b", 3100, point(2))
    scenarios = [
        (application(), request_body(workplace(at=point(120))), 200, "OUTSIDE_SERVICE_AREA"),
        (application(), request_body(), 200, "INSUFFICIENT_DATA"),
        (application([a], {(a.point, target): route(25)}), request_body(workplace(limit=10)), 200, "NO_FEASIBLE"),
        (application([a, b], {(a.point, target): RouteResult("failed"), (b.point, target): route(20)}),
         request_body(), 200, "PARTIAL_ROUTING"),
        (application([a], {(a.point, target): RouteResult("failed")}), request_body(), 503, "ROUTING_UNAVAILABLE"),
        (application([a], planner=False), request_body(), 503, "ROUTING_UNAVAILABLE"),
        (application([a], observed_to=date(2026, 1, 1)), request_body(), 200, "INSUFFICIENT_DATA"),
    ]
    for (app, _), body, code, status in scenarios:
        with TestClient(app) as client:
            result = client.post("/api/v1/optimize", json=body)
        assert result.status_code == code, result.text
        assert result.json()["status"] == status, result.text
        if status == "PARTIAL_ROUTING":
            payload = result.json()
            assert payload["schemes"]["best_value"] is None
            assert payload["metadata"]["routing_failed_count"] == 1
            assert payload["metadata"]["optimality_scope"] == "verified_subset"


def test_explicit_debug_injection_allows_local_candidates_only():
    target = point()
    location = point(1)
    app, _ = application(debug=True, routes={(location, target): route(19, None)})
    debug = {"id": "local", "name": "Local", "lat": location.lat, "lng": location.lng, "coord_type": "wgs84", "rent_median": 2500}
    with TestClient(app) as client:
        result = client.post("/api/v1/optimize", json=request_body(candidates=[debug]))
    assert result.status_code == 200
    data = result.json()
    assert data["schemes"]["lowest_rent"]["community"]["id"] == "local"
    assert data["schemes"]["lowest_rent"]["commute_by_workplace"][0]["one_way_fare"] is None
    assert data["schemes"]["best_value"] is None
    assert data["schemes"]["most_balanced"] is None
    assert data["metadata"]["warnings"] == ["DEBUG_CANDIDATES", "INCOMPLETE_FARE_COVERAGE"]
