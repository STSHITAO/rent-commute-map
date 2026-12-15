"""Offline community-level aggregation and recommendation contract."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
import sqlite3

from fastapi.testclient import TestClient
import pytest

pytest.importorskip("scipy")

from backend.app.demo import create_demo_app
from backend.collection.validation.market import rank_rows
from backend.scripts.community_rents import community_means, save
from backend.tests.test_city_demo import city as demo_city
from backend.tests.wp2_fixtures import CITY, point, request_body, workplace

city = demo_city


def sample(price, **changes):
    return {
        **dict(
            city=CITY,
            district="甲区",
            name="示例一期",
            community_name="示例一期",
            community_id="c",
            listing_status="active",
            reason="eligible",
            rental_type="entire",
            area_sqm=80,
            segment="entire_2br",
            monthly_rent=price,
            source_id="p",
            family="fam",
            lat=32.0,
            lng=118.5,
            coordinate_source="osm",
            observed_at="2026-12-15T01:02:03Z",
        ),
        **changes,
    }


def test_pool_samples_not_layout_averages(tmp_path):
    rows = [
        sample(2000),
        sample(2100),
        sample(4000, segment="entire_3br"),
        sample(3500, listing_status="inactive"),
        sample(1300, rental_type="shared", segment="per_room"),
        sample(1000, rental_type="shared", segment="partial"),
        sample(1300, reason="unlocated"),
        sample(4400, community_id="d", district="乙区"),
    ]
    quotes = community_means(rows)
    pending = community_means(rows, located=False)
    assert len(quotes) == 3
    by_id = {(x["community_id"], x["rental_type"]): x for x in quotes}
    h = by_id["c", "entire"]
    assert (h["mean_rent"], h["median"], h["n"]) == (2700, 2100, 3)
    assert by_id["c", "shared"]["mean_rent"] == 1300
    assert len(pending) == 1 and pending[0]["lat"] is None
    for _ in range(2):
        save(tmp_path, quotes, pending, {})
    with closing(sqlite3.connect(tmp_path / "community.db")) as db:
        assert db.execute("SELECT SUM(n) FROM community_rents").fetchone()[0] == 5
        assert "source_listing_id" not in [x[1] for x in db.execute("pragma table_info(community_rents)")]


def test_budget_and_cash_use_mean_and_median_keeps_its_meaning(city):
    base = ("2br", "entire", "listing")
    key = ("any", "entire", "listing")
    h = replace(city.groups[base]["H"], rent=2700)
    city.mean_groups = {key: {"H": h}}
    city.info[key, "H"] = dict(
        city.info[base, "H"],
        method="community_mean",
        rent_mean=2700,
        observed_rent_median=2100,
        segment="community_entire",
    )
    catalog = SimpleNamespace(release_id="fixture", cities={CITY: city})
    with TestClient(create_demo_app(lambda: catalog)) as client:
        body = request_body(
            workplace("A", point(2.5)),
            workplace("B", point(5)),
            price_mode="community_mean",
            layout="any",
            max_monthly_rent=2699,
        )

        def post():
            return client.post("/api/v1/optimize", json=body)

        assert post().json()["demo_coverage"]["within_budget"] == 0
        body["max_monthly_rent"] = 2700
        best = post().raise_for_status().json()["schemes"]["best_value"]
        assert best["monthly_cash_cost"] == 2700 + 44 * (2 + 3)
        assert best["community"]["rent_mean"] == 2700 and best["community"]["rent_median"] == 2100
        body["layout"] = "2br"
        assert post().status_code == 422


def test_rank_tabs_never_turn_four_plus_into_five_bedrooms():
    tokens = [
        f"鼓楼租金{kind}的小区 示例花园 2000 元/月"
        for _ in range(5)
        for kind in ["最高", "最低", "上涨", "下跌"]
    ]
    assert rank_rows(tokens, "鼓楼", tabs=5)[-1][0] == "over4"
    with pytest.raises(ValueError):
        rank_rows(tokens[:8], "鼓楼", tabs=5)
