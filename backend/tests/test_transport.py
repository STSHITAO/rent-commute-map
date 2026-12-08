import json

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app.engine.metro_provider import MetroNetwork, MetroRoutingProvider
from backend.app.engine.valhalla_provider import VALHALLA_URL, ValhallaRoutingProvider
from backend.app.main import create_app
from backend.app.services.geo import distance_km, gcj02_to_wgs84, wgs84_to_gcj02
from backend.scripts.build_metro_graph import (
    Route,
    Stop,
    cluster_stations,
    line_graph,
    station_matrix,
    station_name,
)


@pytest.mark.parametrize("point", [(121.4737, 31.2304), (118.7969, 32.0603)])
def test_coordinate_transform_round_trip_under_ten_meters(point):
    display = wgs84_to_gcj02(*point)
    assert distance_km(point, display) > 0.01
    assert distance_km(point, gcj02_to_wgs84(*display)) < 0.01


def test_outside_china_coordinates_remain_unchanged():
    assert wgs84_to_gcj02(0.1, 51.0) == gcj02_to_wgs84(0.1, 51.0) == (0.1, 51.0)


def test_valhalla_batches_seconds_and_unreachable_targets():
    targets = {str(index): (121.4 + index / 10000, 31.2) for index in range(102)}
    batches = []

    def handle(request):
        body = json.loads(request.content)
        assert request.url.path == "/sources_to_targets"
        assert body["sources"] == [{"lon": 121.5, "lat": 31.3}]
        assert body["costing"] == "auto"
        batches.append(body["targets"])
        return httpx.Response(
            200,
            json={"sources_to_targets": [[
                {"to_index": index, "time": 120 if target["lon"] != targets["101"][0] else None}
                for index, target in enumerate(body["targets"])
            ][::-1]]},
        )

    with httpx.Client(base_url=VALHALLA_URL, transport=httpx.MockTransport(handle)) as client:
        provider = ValhallaRoutingProvider(targets, client, driving_peak_factor=1.5)
        result = provider.get_commute_minutes((121.5, 31.3), "driving", list(targets) + ["unknown"])

    assert [len(batch) for batch in batches] == [50, 50, 2]
    assert result == {str(index): 3.0 for index in range(101)}


def test_valhalla_reverse_isochrone_is_geojson_in_wgs84():
    geojson = {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature",
            "properties": {"contour": 20},
            "geometry": {"type": "Polygon", "coordinates": [[[121.5, 31.2]]]},
        }],
    }

    def handle(request):
        assert request.url.path == "/isochrone"
        assert json.loads(request.content) == {
            "locations": [{"lon": 121.5, "lat": 31.2}],
            "costing": "bicycle",
            "contours": [{"time": 10}, {"time": 20}],
            "polygons": True,
            "reverse": True,
        }
        return httpx.Response(200, json=geojson)

    with httpx.Client(base_url=VALHALLA_URL, transport=httpx.MockTransport(handle)) as client:
        provider = ValhallaRoutingProvider({}, client)
        assert provider.get_isochrone((121.5, 31.2), "cycling", [20, 10]) == geojson


def test_station_clustering_and_directed_transfer_minutes():
    points = {
        ("n", 1): Stop("甲", (121.0, 31.0)),
        ("n", 2): Stop("换乘", (121.02, 31.0)),
        ("n", 3): Stop(station_name(" 换 乘（上行）地铁站 "), (121.0208, 31.0)),
        ("n", 4): Stop("乙", (121.04, 31.0)),
        ("n", 5): Stop("换乘", (121.10, 31.0)),
    }
    stations, indices = cluster_stations(points)
    assert indices["n", 2] == indices["n", 3] != indices["n", 5]
    routes = [
        Route("1", "1号线", "", False, ((("n", 1), "stop"), (("n", 2), "stop"))),
        Route("2", "2号线", "", False, ((("n", 3), "stop"), (("n", 4), "stop"))),
    ]
    adjacency, states = line_graph("shanghai", routes, stations, indices)
    used = [station for station, state in enumerate(states) if state]
    matrix = station_matrix(adjacency, [states[station] for station in used])
    line1 = distance_km(stations[0].point, stations[1].point) * 60 / 35 + 0.5
    line2 = distance_km(stations[1].point, stations[2].point) * 60 / 35 + 0.5
    assert matrix[0][2] == pytest.approx(line1 + 4.5 + line2, abs=0.0001)
    assert matrix[2][0] is None


@pytest.fixture
def matrix_dir(tmp_path):
    points = [(121.0, 31.0), (121.002, 31.0), (121.10, 31.0), (121.102, 31.0)]
    matrix = [
        [0, 5, 30, None],
        [5, 0, None, 8],
        [30, None, 0, 5],
        [None, 8, 5, 0],
    ]
    data = {
        "city": "shanghai",
        "coord_type": "wgs84",
        "stats": {"station_count": 4},
        "stations": [
            {"name": str(index), "longitude": point[0], "latitude": point[1]}
            for index, point in enumerate(points)
        ],
        "minutes": matrix,
    }
    (tmp_path / "metro_shanghai.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def test_metro_selects_fastest_access_station_combination(matrix_dir):
    network = MetroNetwork.load(matrix_dir / "metro_shanghai.json")
    origin = (121.0, 31.0)
    target = (121.10, 31.0)
    provider = MetroRoutingProvider(network, {"work": target})
    expected = (
        (distance_km(origin, (121.002, 31.0)) + distance_km(target, (121.102, 31.0)))
        * 1.3 * 60 / 4.5 + 8 + 3
    )
    assert np.isinf(network.minutes[0, 3])
    assert provider.get_commute_minutes(origin, "metro", ["work", "unknown"]) == {
        "work": pytest.approx(expected)
    }


def api_payload(mode):
    return {
        "city": "shanghai",
        "max_total_commute_minutes": 90,
        "max_monthly_rent": 7000,
        "layout": "两居",
        "workplaces": [{
            "name": "A", "longitude": 121.1, "latitude": 31.0, "mode": mode,
            "max_commute_minutes": 90, "time_value_yuan_per_hour": 60,
        }],
        "candidates": [{
            "id": "home", "name": "Home", "longitude": 121.0, "latitude": 31.0,
            "layout": "两居", "monthly_rent": 6000, "monthly_fare": 100,
        }],
    }


def test_fastapi_normalizes_coordinates_and_serializes_display_fields(matrix_dir):
    def handle(request):
        if request.url.path == "/status":
            return httpx.Response(200, json={"version": "test"})
        body = json.loads(request.content)
        assert request.url.path == "/sources_to_targets"
        assert body["costing"] == "auto"
        assert body["sources"][0] == pytest.approx({"lon": 121.0, "lat": 31.0})
        assert body["targets"][0] == pytest.approx({"lon": 121.1, "lat": 31.0})
        return httpx.Response(200, json={"sources_to_targets": [[{"time": 600}]]})

    payload = api_payload("driving")
    payload["coord_type"] = "gcj02"
    for point in [*payload["workplaces"], *payload["candidates"]]:
        point["longitude"], point["latitude"] = wgs84_to_gcj02(point["longitude"], point["latitude"])

    with TestClient(create_app(matrix_dir, transport=httpx.MockTransport(handle))) as client:
        health = client.get("/health").json()
        response = client.post("/api/v1/optimize", json=payload)
        assert client.post("/api/v1/optimize", json={**payload, "city": "other"}).status_code == 422

    assert health == {
        "status": "degraded", "valhalla_reachable": True,
        "metro": {"shanghai": {"station_count": 4}, "nanjing": None},
    }
    assert response.status_code == 200, response.text
    result = response.json()["best_value"]
    assert result["total_commute_minutes"] == pytest.approx(13.5)
    assert result["community"]["longitude"] == pytest.approx(121.0)
    assert result["community"]["gcj02_lng"] == pytest.approx(payload["candidates"][0]["longitude"])
    assert result["commutes"][0]["workplace"]["gcj02_lat"] == pytest.approx(
        payload["workplaces"][0]["latitude"]
    )


def test_fastapi_routes_metro_when_valhalla_is_unavailable(matrix_dir):
    def unavailable(request):
        raise httpx.ConnectError("unavailable", request=request)

    with TestClient(create_app(matrix_dir, transport=httpx.MockTransport(unavailable))) as client:
        assert client.get("/health").json()["valhalla_reachable"] is False
        metro = client.post("/api/v1/optimize", json=api_payload("metro"))
        assert metro.status_code == 200
        assert metro.json()["best_value"]["total_commute_minutes"] > 0
        assert client.post("/api/v1/optimize", json=api_payload("walking")).status_code == 503
        assert client.post(
            "/api/v1/optimize", json={**api_payload("metro"), "city": "nanjing"}
        ).status_code == 503
