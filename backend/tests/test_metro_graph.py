import math
from dataclasses import asdict, replace

import pytest

from backend.app.engine.metro_provider import MetroProvider, ResidentialAccessIndex
from backend.app.services.geo import distance_km
from backend.scripts.build_metro_graph import build_access, build_places
from backend.tests.wp2_fixtures import CITY, city_config, point
from backend.tests.wp3_fixtures import network_from_data, pattern, station_group, stop_map, topology, transfer


@pytest.mark.parametrize("separation", [.105, 7.63])
def test_near_or_7630m_same_name_does_not_create_transfer(tmp_path, separation):
    delta = separation / distance_km(point(), point(1))
    stops = stop_map(point(-3), point(), point(delta), point(delta + 3), names=["起点", "同名", "同名", "终点"])
    assert distance_km(stops["n", 2].point, stops["n", 3].point) == pytest.approx(separation, abs=.00001)
    patterns = [pattern("10", "1", [1, 2]), pattern("20", "2", [3, 4])]
    artifact = topology(patterns, stops)
    net = network_from_data(tmp_path, artifact)
    assert net.stats["component_sizes"] == [2, 2]
    assert math.isinf(net.minutes[0, 3])
    assert len([station for station in net.stations if station.name == "同名"]) == 2
    if separation > 1:
        with pytest.raises(ValueError, match="exceeds merge distance"):
            topology(patterns, stops, station_groups=[station_group("hub", 2, 3)])
        with pytest.raises(ValueError, match="exceeds transfer distance"):
            topology(patterns, stops, transfers=[transfer(2, 3)])


@pytest.mark.parametrize("same_station", [True, False])
def test_evidenced_directed_graph_restores_transfer_and_directions(tmp_path, same_station):
    stops = stop_map(point(-4), point(), point(.12), point(4.5), point(8))
    patterns = [
        pattern("10", "1", [1, 2]), pattern("11", "1", [2, 1], direction="inbound"),
        pattern("20", "2", [3, 4]), pattern("21", "2", [3, 5], direction="branch"),
    ]
    evidence = (
        {"station_groups": [station_group("hub", 2, 3, with_transfer=True)]}
        if same_station else {"transfers": [transfer(2, 3)]}
    )
    artifact = topology(patterns, stops, **evidence)
    net = network_from_data(tmp_path, artifact)
    planner = MetroProvider(net, city_config())
    result, = planner.evaluate_many(
        [point(-4)], point(4.5), max_home_walk_minutes=10, max_commute_minutes=90,
    )
    route = result.route
    assert route is not None
    assert [row.kind for row in route.segments] == ["home_walk", "initial_wait", "ride", "transfer", "ride", "work_walk"]
    assert [row.direction_id for row in route.segments if row.kind == "ride"] == ["outbound", "outbound"]
    assert route.segments[3].walk_minutes == 2
    assert route.segments[3].wait_minutes == 2.5
    assert route.minutes == pytest.approx(sum(row.minutes for row in route.segments))
    branch, = planner.evaluate_many([point(-4)], point(8), max_home_walk_minutes=10, max_commute_minutes=90)
    assert branch.route.segments[-2].direction_id == "branch"
    assert branch.route.route_id != route.route_id
    reverse, = planner.evaluate_many([point(4.5)], point(-4), max_home_walk_minutes=10, max_commute_minutes=90)
    assert reverse.status == "unreachable"


def test_station_merge_alone_does_not_authorize_cross_platform_transfer(tmp_path):
    artifact = topology(
        [pattern("10", "1", [1, 2]), pattern("20", "2", [3, 4])],
        stop_map(point(-4), point(), point(.12), point(4)),
        station_groups=[station_group("hub", 2, 3)],
    )
    net = network_from_data(tmp_path, artifact)
    board, alight = [list(net.graph.by_station).index(key) for key in ("n:1", "n:4")]
    assert math.isinf(net.minutes[board, alight])


def test_equal_time_predecessors_keep_distinct_billing_scopes(tmp_path):
    artifact = topology(
        [pattern("10", "1", [1, 2]), pattern("20", "2", [1, 2])],
        stop_map(point(), point(5)),
        fare_scopes={"10": "base", "20": "express"},
    )
    net = network_from_data(tmp_path, artifact)
    paths = net.graph.paths("n:1", "n:2", net.minutes[0, 1])
    assert [scope for scope, _ in paths] == ["base", "express"]
    assert all(len(path) == 1 and path[0].kind == "ride" for _, path in paths)


def test_access_exports_every_station_through_25_minutes_and_places_preserve_ids(tmp_path):
    points = [point(offset) for offset in (0, .25, .5, .75, 1, 1.3, 2.8)]
    artifact = topology([pattern("10", "1", range(1, 8))], stop_map(*points, names=["同名"] * 7))
    catalog = {"city": CITY, "catalog_version": "c1", "communities": [{"community_id": "h", "point": asdict(points[0])}]}
    access = build_access(city_config(), artifact, catalog, "a3", "walk3")
    assert [(row["station_id"]) for row in access["homes"]["h"]] == [f"n:{i}" for i in range(1, 7)]
    net = network_from_data(tmp_path, artifact)
    index = ResidentialAccessIndex(
        access, net, [{"community_id": "h", "lat": points[0].lat, "lng": points[0].lng, "catalog_version": "c1"}],
    )
    router = MetroProvider(net, city_config(), access_index=index)
    shorter, = router.evaluate_many([points[0]], points[-1], max_home_walk_minutes=10, max_commute_minutes=60)
    wider, = router.evaluate_many([points[0]], points[-1], max_home_walk_minutes=25, max_commute_minutes=60)
    oracle, = MetroProvider(net, city_config()).evaluate_many(
        [points[0]], points[-1], max_home_walk_minutes=25, max_commute_minutes=60,
    )
    assert wider == oracle
    assert shorter.route.minutes >= wider.route.minutes
    assert index.walks(points[0], 26) is None
    places = build_places(city_config(), artifact, [], "p3")
    assert len({item["place_id"] for item in places["items"]}) == 7


def test_roundtrip_with_repeated_first_stop_remains_routable_across_wrap(tmp_path):
    artifact = topology(
        [pattern("10", "1", [1, 2, 3, 1], loop=True)], stop_map(point(), point(6), point(12)),
    )
    net = network_from_data(tmp_path, artifact)
    result, = MetroProvider(net, city_config()).evaluate_many(
        [point(12)], point(6), max_home_walk_minutes=10, max_commute_minutes=90,
    )
    rides = [segment for segment in result.route.segments if segment.kind == "ride"]
    assert [(item.from_station_id, item.to_station_id) for item in rides] == [("n:3", "n:1"), ("n:1", "n:2")]


def test_equal_time_fare_scopes_survive_converging_predecessors(tmp_path):
    artifact = topology(
        [pattern("10", "1", [1, 2]), pattern("20", "2", [2, 3]),
         pattern("30", "3", [2, 3]), pattern("40", "4", [3, 4])],
        stop_map(point(), point(4), point(8), point(12)),
        station_groups=[station_group("switch-one", 2, with_transfer=True),
                        station_group("switch-two", 3, with_transfer=True)],
        fare_scopes={"10": "base", "20": "base", "30": "express", "40": "base"},
    )
    net = network_from_data(tmp_path, artifact)
    keys = [station.station_id for station in net.stations]
    paths = net.graph.paths("n:1", "n:4", net.minutes[keys.index("n:1"), keys.index("n:4")])
    assert [scope for scope, _ in paths] == ["base", "multi:base|express"]
    assert [[edge.kind for edge in path] for _, path in paths] == [["ride", "transfer", "ride", "transfer", "ride"]] * 2


def test_missing_operator_uses_only_configured_network_title(tmp_path):
    correct = replace(pattern("10", "2", [1, 2]), operator="", name=city_config().display_name + "地铁2号线")
    other = replace(pattern("20", "2", [2, 3]), operator="Neighbor Metro", name=correct.name)
    artifact = topology([correct, other], stop_map(point(), point(4), point(8)))
    net = network_from_data(tmp_path, artifact)
    assert set(net.graph.states) == {"10:0", "10:1"}
