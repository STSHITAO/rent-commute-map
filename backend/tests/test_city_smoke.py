"""Offline smoke cases against the bundled station matrices."""

from pathlib import Path

import pytest

from backend.app.config.city_config import CityConfigRegistry
from backend.app.engine.metro_provider import MetroNetwork, MetroProvider


DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "processed"
METRO_PAIRS = [
    ("shanghai", "人民广场", "张江高科"),
    ("shanghai", "陆家嘴", "漕河泾开发区"),
    ("nanjing", "新街口", "软件大道"),
    ("nanjing", "元通", "仙林中心"),
]


@pytest.fixture(scope="module")
def validation_cities():
    configs = CityConfigRegistry.load()
    return {
        city: (MetroNetwork.load(DATA_DIR / f"metro_{city}.json"), configs[city])
        for city in {city for city, _, _ in METRO_PAIRS}
    }


@pytest.mark.parametrize("city,start,end", METRO_PAIRS)
def test_real_metro_station_matrix_without_network(validation_cities, city, start, end):
    network, config = validation_cities[city]
    assert network.stats["station_count"] >= 100
    assert network.stats["largest_component_share"] >= 0.9
    if city == "shanghai":
        assert "花桥" in network.names
    first, second = (network.points[network.names.index(name)] for name in (start, end))
    provider = MetroProvider(network, config)
    for home, work in ((first, second), (second, first)):
        result, = provider.evaluate_many([home], work, max_home_walk_minutes=15, max_commute_minutes=150)
        assert result.status == "ok"
        assert 8 <= result.route.minutes <= 150
        assert result.route.fare.fare_fen is None
