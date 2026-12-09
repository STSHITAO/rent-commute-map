"""Small evidence-backed directed topology fixtures without OSM files."""

from backend.app.engine.metro_provider import MetroNetwork
from backend.scripts.build_metro_graph import Route, Stop, build_city, write_artifact
from backend.tests.wp2_fixtures import CITY, city_config, point


def pattern(identifier, line, sequence, *, direction="outbound", loop=False):
    config = city_config()
    return Route(
        line, line, config.metro_build.network_ids[0], loop,
        tuple((("n", stop), "stop") for stop in sequence), identifier, direction,
    )


def stop_map(*points, names=None):
    return {
        ("n", index): Stop(names[index - 1] if names else f"站{index}", location)
        for index, location in enumerate(points, start=1)
    }


def topology(routes, stops, **evidence):
    return build_city(city_config(), routes, stops, {"city": CITY, "schema_version": 1, **evidence}, "m3")


def network_from_data(directory, artifact):
    path = directory / "metro_fixture.json"
    write_artifact(path, artifact)
    return MetroNetwork.load(path)


def minimal_topology():
    return topology(
        [pattern("100", "1", [1, 2])], stop_map(point(), point(6)), fare_scopes={"100": "test_scope"},
    )


def transfer(first, second, walk=2, wait=2.5, *, identifier="passage-1"):
    return {
        "from_stop_id": f"n:{first}", "to_stop_id": f"n:{second}", "walk_minutes": walk,
        "wait_minutes": wait, "evidence_id": identifier, "bidirectional": True,
    }


def station_group(identifier, *stops, with_transfer=False):
    group = {"station_id": identifier, "stop_ids": [f"n:{stop}" for stop in stops], "evidence_id": f"group:{identifier}"}
    return {**group, "walk_minutes": 2, "wait_minutes": 2.5} if with_transfer else group
