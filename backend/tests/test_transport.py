import json

import httpx
import pytest

from backend.app.engine.valhalla_provider import VALHALLA_URL, ValhallaRoutingProvider
from backend.app.services.geo import Coordinates, Point, distance_km, gcj02_to_wgs84, wgs84_to_gcj02
from backend.scripts.build_metro_graph import station_name


@pytest.mark.parametrize("point", [Point(lat=31.2304, lng=121.4737), Point(lat=32.0603, lng=118.7969)])
def test_local_coordinate_conversion(point):
    display = wgs84_to_gcj02(point)
    shifted = Coordinates(lat=display.gcj02_lat, lng=display.gcj02_lng)
    assert abs(shifted.lng - point.lng) > 0.001
    assert distance_km(point, gcj02_to_wgs84(shifted)) < 0.01
    london = Point(lat=51.0, lng=.1)
    assert wgs84_to_gcj02(london).gcj02_lng == london.lng


def test_valhalla_batches_seconds_and_unreachable_targets_offline():
    targets = {str(index): Point(lat=31.2, lng=121.4 + index / 10000) for index in range(102)}
    batches = []

    def handle(request):
        body = json.loads(request.content)
        assert request.url.path == "/sources_to_targets"
        assert body["sources"] == [{"lon": 121.5, "lat": 31.3}]
        assert body["costing"] == "auto"
        batches.append(body["targets"])
        return httpx.Response(200, json={"sources_to_targets": [[
            {"to_index": index, "time": 120 if target["lon"] != targets["101"].lng else None}
            for index, target in enumerate(body["targets"])
        ][::-1]]})

    with httpx.Client(base_url=VALHALLA_URL, transport=httpx.MockTransport(handle)) as client:
        provider = ValhallaRoutingProvider(targets, client, driving_peak_factor=1.5)
        result = provider.get_commute_minutes(Point(lat=31.3, lng=121.5), "driving", list(targets) + ["unknown"])

    assert [len(batch) for batch in batches] == [50, 50, 2]
    assert result == {str(index): 3.0 for index in range(101)}


def test_valhalla_reverse_isochrone_requests_wgs84_offline():
    geojson = {"type": "FeatureCollection", "features": []}

    def handle(request):
        assert request.url.path == "/isochrone"
        assert json.loads(request.content) == {
            "locations": [{"lon": 121.5, "lat": 31.2}], "costing": "bicycle",
            "contours": [{"time": 10}, {"time": 20}], "polygons": True, "reverse": True,
        }
        return httpx.Response(200, json=geojson)

    with httpx.Client(base_url=VALHALLA_URL, transport=httpx.MockTransport(handle)) as client:
        provider = ValhallaRoutingProvider({}, client)
        assert provider.get_isochrone(Point(lat=31.2, lng=121.5), "cycling", [20, 10]) == geojson


def test_metro_station_name_keeps_normalized_chinese_name():
    assert station_name(" 换 乘（上行）地铁站 ") == "换乘"
