"""Tiny local OSM and disposable release data for WP4a tests."""

import sys

import pytest
from datetime import datetime

from backend.app.db.quality_gate import ListingMatches
from backend.app.db.release_files import atomic_json
from backend.app.db.release_publisher import ReleasePublisher
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.build_metro_graph import read_json
from backend.tests.wp1_fixtures import CITY, NOW, fill_unit, holdouts, plan, supply_fixture_review
from backend.tests.wp2_fixtures import point


def invoke(monkeypatch, module, *args):
    monkeypatch.setattr(sys, "argv", [module.__name__, *map(str, args)])
    return module.main()


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def cli_config(root, store):
    cities = root / "cities"
    cities.mkdir()
    atomic_json(cities / f"{CITY}.yaml", store.cities[CITY].model_dump(mode="json"))
    sources = root / "sources.yaml"
    atomic_json(sources, {"schema_version": 1, "sources": [record.model_dump(mode="json") for record in store.sources.values()]})
    return cities, sources


def write_tiny_pbf(path, config):
    import osmium
    from osmium.osm.mutable import Node, Relation, Way

    labels = [(1, "起点", point(.05)), (2, "枢纽", point(.3)), (3, "枢纽", point(.6)), (4, "终点", point(9))]
    with osmium.SimpleWriter(path, overwrite=True) as writer:
        for key, name, location in labels:
            writer.add_node(Node(id=key, location=(location.lng, location.lat), tags={"name": name, "public_transport": "stop_position"}))
        for index, location in enumerate((point(.12), point(.35), point(.48, lat=30.002)), 20):
            writer.add_node(Node(id=index, location=(location.lng, location.lat), tags={
                "name": "候选住宅" if index == 20 else "", "place": "neighbourhood", "addr:district": "一区",
            }))
        writer.add_way(Way(id=90, nodes=[20, 21, 22, 20], tags={"landuse": "residential", "name": "候选住宅区"}))
        for relation, sequence, direction in ((10, [1, 2, 3, 4], "终点"), (11, [4, 3, 2, 1], "起点")):
            writer.add_relation(Relation(
                id=relation, members=[("n", key, "stop") for key in sequence],
                tags={"route": "subway", "type": "route", "ref": "1", "to": direction,
                      "operator": config.display_name + "地铁", "name": f"夹具线路 {direction}"},
            ))


def release_with_fares(tmp_path, raw_store, transport):
    directory, traffic = transport
    config = raw_store.cities[CITY]
    ids = [station["station_id"] for station in read_json(directory / "metro.json")["stations"]]
    quotes = [
        {"board_station_id": first, "alight_station_id": second, "fare_scope_id": "test_scope",
         "evidence_type": "operator_station_pair", "evidence_id": "fixture-fares", "fare_fen": 350}
        for first in ids for second in ids if first != second
    ]
    atomic_json(directory / "fare.json", build_fares(
        config, ids, {"schema_version": 1, "city": CITY, "station_pairs": quotes}, traffic[CITY]["fare_version"],
    ))
    fill_unit(raw_store, "complete", "2br")
    publisher = ReleasePublisher(tmp_path, raw_store.cities, raw_store.sources)
    with pytest.MonkeyPatch.context() as patch:
        supply_fixture_review(patch)
        assert publisher.publish(
            "case-fixture", store=raw_store, plans=[plan("complete")], holdouts=holdouts(), matches=ListingMatches(),
            traffic=traffic, traffic_dir=directory, algorithm_version="wp4a", now=NOW,
        )["published"]
    return publisher


def case(case_id="single", *, mode="single", budget=6500, moving=None, point_input=False):
    work = {"workplace_id": "A", "max_commute_minutes": 55}
    if point_input:
        work.update(lat=30.000123, lng=120.090123, coord_type="wgs84", name="保密公司门牌123室")
    else:
        work["station_id"] = "n:4"
    workplaces = [work]
    if mode == "couple":
        workplaces.append({"workplace_id": "B", "station_id": "n:3", "max_commute_minutes": 55})
    return {"id": case_id, "request": {
        "city": CITY, "mode_type": mode, "commute_mode": "metro", "layout": "2br",
        "workplaces": workplaces, "max_monthly_rent": budget, **({"moving": moving} if moving else {}),
    }}
