import hashlib
import json

import pytest
import yaml
from pydantic import ValidationError

from backend.app.config.city_config import CityConfigRegistry, calculate_stepped_fare_fen
from backend.app.services.geo import Point
from backend.tests.wp2_fixtures import CITY, city_config


def test_default_config_and_third_city_load_without_branches(tmp_path):
    configs = CityConfigRegistry.load()
    assert set(configs) == {"nanjing", "shanghai"}
    assert all(not config.open_layouts for config in configs.values())
    third = city_config()
    payload = third.model_dump(mode="json")
    (tmp_path / f"{CITY}.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    registry = CityConfigRegistry.load(tmp_path)
    assert set(registry) == {CITY}
    bounds = registry[CITY]
    assert bounds.contains_point(Point(lat=29, lng=119))
    assert bounds.contains_point(Point(lat=31, lng=121))
    assert not bounds.contains_point(Point(lat=31.00001, lng=121))
    (tmp_path / "wrong.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="city ID"):
        CityConfigRegistry.load(tmp_path)


def test_verified_geojson_supports_boundary_and_excludes_holes(tmp_path):
    geometry = {
        "type": "Polygon",
        "coordinates": [
            [[119, 29], [121, 29], [121, 31], [119, 31], [119, 29]],
            [[119.5, 29.5], [120.5, 29.5], [120.5, 30.5], [119.5, 30.5], [119.5, 29.5]],
        ],
    }
    raw = json.dumps(geometry).encode()
    (tmp_path / "area.json").write_bytes(raw)
    config = city_config().model_dump(mode="json")
    config["service_area"] = {
        "kind": "geojson", "status": "verified", "path": "area.json", "sha256": hashlib.sha256(raw).hexdigest(),
    }
    (tmp_path / f"{CITY}.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    city = CityConfigRegistry.load(tmp_path)[CITY]
    assert city.contains_point(Point(lat=29, lng=119))
    assert city.contains_point(Point(lat=30, lng=119.5))
    assert not city.contains_point(Point(lat=30, lng=120))
    (tmp_path / "area.json").write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="checksum"):
        CityConfigRegistry.load(tmp_path)


@pytest.mark.parametrize("city", ["nanjing", "shanghai"])
def test_fare_tiers_and_unbounded_tail_use_exact_meters_and_fen(city):
    policy = CityConfigRegistry.load()[city].fare
    for index, (upper, fare) in enumerate(policy.tiers):
        assert calculate_stepped_fare_fen(upper, policy) == fare
        next_fare = policy.tiers[index + 1][1] if index + 1 < len(policy.tiers) else fare + policy.tail.add_fen
        assert calculate_stepped_fare_fen(upper + 1, policy) == next_fare
    upper, fare = policy.tiers[-1]
    assert calculate_stepped_fare_fen(upper + policy.tail.step_m, policy) == fare + policy.tail.add_fen
    steps = 2 ** 53
    assert calculate_stepped_fare_fen(upper + steps * policy.tail.step_m + 1, policy) == fare + (steps + 1) * policy.tail.add_fen
    with pytest.raises(ValueError):
        calculate_stepped_fare_fen(1.01, policy)


@pytest.mark.parametrize("field,value", [("lat", True), ("lat", 90.01), ("lng", float("nan")), ("lng", float("inf"))])
def test_point_rejects_invalid_coordinates(field, value):
    raw = {"lat": 30.0, "lng": 120.0}
    raw[field] = value
    with pytest.raises(ValueError):
        Point(**raw)


def test_config_rejects_invalid_types_and_unverified_open_layouts(tmp_path):
    payload = city_config().model_dump(mode="json")
    payload["fare"]["tiers"][0][0] = "4000"
    path = tmp_path / f"{CITY}.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError):
        CityConfigRegistry.load(tmp_path)
    payload["fare"]["tiers"][0][0] = 4000
    payload["service_area"]["status"] = "draft"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError):
        CityConfigRegistry.load(tmp_path)
