"""Check browser-only routes against the synthetic three-station demo city."""

from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("scipy")

from backend.tests import test_city_demo
from backend.tests.wp2_fixtures import CITY, home, point, request_body, workplace
from web_demo import server

city = test_city_demo.city


@pytest.fixture
def client(city, monkeypatch, tmp_path):
    catalog = SimpleNamespace(release_id="fixture", cities={CITY: city})
    monkeypatch.setattr(server.app.state, "demo", catalog, raising=False)
    monkeypatch.setattr(server, "DATA", tmp_path)
    # Avoid the application lifespan, which would load the real study data.
    with closing(TestClient(server.app)) as browser:
        yield browser


def test_preview_map_uses_ride_edges_only(client):
    params = {"release_id": "fixture"}
    network = client.get(f"/preview/network/{CITY}", params=params).raise_for_status().json()
    stops = network["stations"]
    assert sorted(s["name"] for s in stops.values()) == ["A", "B", "X"]
    assert [(line, sorted([stops[a]["name"], stops[b]["name"]])) for line, a, b in network["edges"]] == [
        ("1", ["A", "X"]),
        ("2", ["B", "X"]),
    ]
    streets = client.get(f"/preview/streets/{CITY}", params=params).raise_for_status()
    assert streets.json() == {"type": "FeatureCollection", "features": []}


def test_full_list_matches_optimization_and_respects_limits(client):
    body = request_body(workplace("A", point(2.5)), workplace("B", point(5)), release_id="fixture")
    result = client.post("/api/v1/optimize", json=body).raise_for_status().json()
    candidates = "/preview/candidates"
    rows = client.post(candidates, json=body).raise_for_status().json()
    assert len(rows) == result["demo_coverage"]["feasible_count"] == 1
    assert rows[0] == result["schemes"]["best_value"]
    for change in (dict(max_monthly_rent=1999), dict(max_total_commute_minutes=1), dict(min_samples=6)):
        assert client.post(candidates, json={**body, **change}).raise_for_status().json() == []


def test_explain_distinguishes_total_limit_and_rechecks_suggestion(client):
    body = request_body(
        workplace("A", point(2.5)),
        workplace("B", point(5)),
        release_id="fixture",
        max_total_commute_minutes=1,
    )
    stats = client.post("/preview/explain", json=body).raise_for_status().json()
    assert [p["count"] for p in stats["people"]] == [1, 1]
    assert stats["both_count"] == 1 and stats["total_count"] == stats["final_count"] == 0
    body["max_total_commute_minutes"] = stats["suggestion"]["total"]
    result = client.post("/api/v1/optimize", json=body).raise_for_status().json()
    assert result["demo_coverage"]["feasible_count"] == stats["suggestion"]["count"] == 1
    body["max_monthly_rent"] = 1999
    empty = client.post("/preview/explain", json=body).raise_for_status().json()
    assert empty["home_count"] == 0 and empty["suggestion"] is None


def test_access_and_optional_landmarks(client):
    params = {"release_id": "fixture"}
    assert client.get(f"/preview/landmarks/{CITY}", params=params).json() == []
    p = request_body(workplace("A", point(2.5)))["workplaces"][0]
    coords = {key: p[key] for key in ("lat", "lng", "coord_type")}
    check = client.post(f"/preview/access/{CITY}", params=params, json=coords).raise_for_status().json()
    assert check["inside"] and check["walk"] == pytest.approx(0)


def test_reference_requires_a_specific_unit_and_supported_observations(client, city):
    body = request_body(release_id="fixture")

    def reference(**changes):
        return client.post("/preview/reference", json={**body, **changes}).raise_for_status().json()

    assert reference() is None
    key = ("2br", "entire", "listing")
    for i, price in enumerate((2500, 3000, 3500)):
        h = home(f"unit-{i}", price, point(i / 10))
        city.groups[key][h.id] = h
        city.info[key, h.id] = city.info[key, "H"]
    assert reference()["rent_median"] == 3000
    assert reference(layout="any") is None
    assert reference(price_mode="area_only") is None


def test_preview_rejects_stale_requests_and_keeps_api_contract_separate(client):
    assert client.get("/").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/optimize" in paths and not any(p.startswith("/preview/") for p in paths)
    assert client.get(f"/preview/network/{CITY}", params={"release_id": "stale"}).status_code == 409
    assert client.post("/preview/candidates", json=request_body(release_id="stale")).status_code == 409
