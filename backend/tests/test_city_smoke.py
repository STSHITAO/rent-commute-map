"""Smoke tests against the generated OSM metro data and optional live Valhalla."""

from pathlib import Path

import httpx
import pytest

from backend.app.engine.metro_provider import MetroNetwork, MetroRoutingProvider
from backend.app.engine.valhalla_provider import (
    VALHALLA_URL,
    ValhallaRoutingProvider,
    valhalla_is_reachable,
)


DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "processed"
METRO_PAIRS = [
    ("shanghai", "人民广场", "张江高科"),
    ("shanghai", "陆家嘴", "漕河泾开发区"),
    ("nanjing", "新街口", "软件大道"),
    ("nanjing", "元通", "仙林中心"),
]


@pytest.fixture(scope="module")
def networks():
    return {
        city: MetroNetwork.load(DATA_DIR / f"metro_{city}.json") for city in ("shanghai", "nanjing")
    }


def _points(network, start, end):
    return [tuple(network.coordinates[network.names.index(station)]) for station in (start, end)]


@pytest.mark.parametrize("city,start,end", METRO_PAIRS, ids=[
    "sh-people-square-zhangjiang", "sh-lujiazui-caohejing",
    "nj-xinjiekou-ruanjiandadao", "nj-yuantong-xianlin",
])
def test_real_metro(networks, city, start, end):
    network = networks[city]
    assert network.stats["station_count"] >= 100
    assert network.stats["largest_component_share"] >= 0.9
    if city == "shanghai":
        assert "花桥" in network.names
    origin, destination = _points(network, start, end)
    provider = MetroRoutingProvider(network, {"start": origin, "end": destination})
    forward = provider.get_commute_minutes(origin, "metro", ["end"])["end"]
    backward = provider.get_commute_minutes(destination, "metro", ["start"])["start"]
    print(f"{city} {start} <-> {end} metro: {forward:.2f} / {backward:.2f} min")
    assert 8 <= forward <= 150
    assert 8 <= backward <= 150


@pytest.fixture(scope="module")
def live_valhalla():
    with httpx.Client(base_url=VALHALLA_URL, timeout=10, trust_env=False) as client:
        if not valhalla_is_reachable(client):
            pytest.skip("Local Valhalla /status is unavailable.")
        yield client


@pytest.mark.parametrize("city,start,end", [METRO_PAIRS[1], METRO_PAIRS[3]], ids=[
    "sh-lujiazui-caohejing", "nj-yuantong-xianlin",
])
def test_real_driving(live_valhalla, networks, city, start, end):
    origin, destination = _points(networks[city], start, end)
    provider = ValhallaRoutingProvider({"start": origin, "end": destination}, live_valhalla)
    forward = provider.get_commute_minutes(origin, "driving", ["end"])["end"]
    backward = provider.get_commute_minutes(destination, "driving", ["start"])["start"]
    print(f"{city} {start} <-> {end} driving: {forward:.2f} / {backward:.2f} min")
    assert 5 <= forward <= 150
    assert 5 <= backward <= 150
