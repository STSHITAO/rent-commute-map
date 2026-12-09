"""Optional V1.1 smoke. Run this file explicitly with a local Valhalla service."""

import httpx
import pytest

from backend.app.engine.valhalla_provider import VALHALLA_URL, ValhallaRoutingProvider, valhalla_is_reachable
from backend.tests.test_city_smoke import validation_cities  # pytest fixture


@pytest.mark.parametrize("city,start,end", [
    ("shanghai", "陆家嘴", "漕河泾开发区"),
    ("nanjing", "元通", "仙林中心"),
])
def test_real_driving(validation_cities, city, start, end):
    matrix, _ = validation_cities[city]
    first, second = (matrix.points[matrix.names.index(name)] for name in (start, end))
    with httpx.Client(base_url=VALHALLA_URL, timeout=10, trust_env=False) as client:
        if not valhalla_is_reachable(client):
            pytest.skip("Local Valhalla /status is unavailable")
        provider = ValhallaRoutingProvider({"start": first, "end": second}, client)
        assert 5 <= provider.get_commute_minutes(first, "driving", ["end"])["end"] <= 150
        assert 5 <= provider.get_commute_minutes(second, "driving", ["start"])["start"] <= 150
