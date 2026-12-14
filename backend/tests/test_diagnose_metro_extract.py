import pytest

from backend.app.engine.fare_provider import FareMatrix
from backend.app.engine.metro_provider import MetroNetwork
from backend.scripts.build_metro_graph import read_json
from backend.scripts.diagnose_metro_extract import diagnose, inspect_patterns
from backend.tests.wp2_fixtures import CITY, city_config, point
from backend.tests.wp3_fixtures import pattern, stop_map
from backend.tests.wp4a_fixtures import write_tiny_pbf


def test_missing_node_and_asymmetric_terminus_are_different_diagnostics():
    routes = [
        pattern("10", "A", [1, 2, 4], direction="丁"),
        pattern("11", "A", [4, 2, 1], direction="甲"),
        pattern("20", "B", [1, 2], direction="丙"),
        pattern("21", "B", [3, 2, 1], direction="甲"),
    ]
    stops = stop_map(point(), point(2), point(4), names=["甲", "乙", "丙"])
    rows, asymmetric = inspect_patterns(city_config(), routes, stops)
    assert rows[0]["gaps"] == [{"position": 2, "stop": "n:4", "reason": "missing_node_or_way"}]
    assert rows[1]["stops"] == [None, "乙", "甲"]
    assert asymmetric == ["B"]
    assert not rows[2]["gaps"] and rows[2]["destination_mismatch"]
    assert not rows[3]["destination_mismatch"]


def test_unreviewed_graph_and_empty_fares_cannot_be_loaded_as_production(tmp_path):
    files = [tmp_path / "a.osm.pbf", tmp_path / "b.osm.pbf"]
    for path in files:
        write_tiny_pbf(path, city_config())
    target = tmp_path / "diagnosis"
    stats = diagnose(city_config(), files, target)
    audit = read_json(target / "audit.json")
    assert stats == audit["stats"] and len(audit["patterns"]) == 2
    assert len(audit["inputs"]) == 2 and stats["places"] == 4 and stats["known_fares"] == 0
    for kind in ("metro", "places", "fare"):
        data = read_json(target / f"{kind}.json")
        assert data["diagnostic_only"] and f"draft_{kind}" in data and "schema_version" not in data
    with pytest.raises((ValueError, KeyError)):
        MetroNetwork.load(target / "metro.json")
    with pytest.raises((ValueError, KeyError)):
        FareMatrix.load(target / "fare.json", CITY, ["n:1", "n:2", "n:3", "n:4"])
    for invalid in (target, tmp_path / "releases" / "x"):
        with pytest.raises(ValueError, match="diagnostic directory"):
            diagnose(city_config(), files, invalid)
