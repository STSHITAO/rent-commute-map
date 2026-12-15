"""Offline checks for the transient community-mean overlay and sample thresholds."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

pytest.importorskip("scipy")

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.rent_contract import parse_instant
from backend.app.demo import select_rows
from backend.collection import name_search as ns
from backend.collection import target_quotes, rent_index
from backend.tests.wp2_fixtures import home
from web_demo.auto_rents import priced_city

AT = "2026-12-15T01:00:00Z"
UNIT = ("any", "entire", "listing")
AREA = ("2br", "entire", "listing")
ROW = dict(community_id="H", name="甲花园", district="黄浦区")


@pytest.fixture
def city(monkeypatch, tmp_path):
    monkeypatch.setattr(ns, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(ns.time, "time", lambda: parse_instant(AT).timestamp() + 10)
    h = replace(home("H", 4300), name=ROW["name"], district=ROW["district"], independent_sample_count=0)
    return SimpleNamespace(
        cfg=CityConfigRegistry.load()["shanghai"],
        rent_version="static",
        groups={},
        area_groups={AREA: {"H": h}},
        area_count=1,
        points={"H": h.point},
        mean_groups={},
        mean_stats=None,
        info={(AREA, "H"): {"coordinate_source": "osm"}},
    )


def save(city, rents, *, mode="entire", area=65, at=AT):
    cards = [
        dict(
            source_listing_id=str(8000 + i),
            community_name=ROW["name"],
            district=ROW["district"],
            listing_status="active",
            layout="2br",
            rental_type=mode,
            monthly_rent=rent,
            area_sqm=area,
        )
        for i, rent in enumerate(rents)
    ]
    page = ns.project(city.cfg, mode, ROW, "shzfzl", cards, at)
    with closing(ns.connect()) as db:
        ns.save_page(db, "shanghai", mode, ROW, page)
    return page["rows"]


def test_new_community_is_selectable_with_real_quantiles_and_no_snapshot_mutation(city):
    save(city, [2000, 3000, 5500, 5500])
    v = priced_city(city, "entire")
    assert v.rent_version != city.rent_version
    assert priced_city(city, "entire").rent_version == v.rent_version
    selected, quotes, _, _ = select_rows(v, "any", "entire", "listing", "community_mean", 3)
    h = selected["H"]
    assert (h.rent, h.rent_p25, h.rent_p75, h.independent_sample_count) == (3500, 2500, 4250, 3)
    assert h.confidence == "low_sample" and h.point == city.points["H"]
    assert v.mean_stats == dict(communities=1, samples=3, observed_to=date(2026, 12, 15))
    assert v.area_count == 0 and city.area_count == 1
    assert not select_rows(v, "any", "entire", "listing", "community_mean", 6)[0]
    assert quotes["H"]["observed_rent_median"] == 3000
    assert quotes["H"]["area_median"] == 65 and quotes["H"]["coordinate_source"] == "osm"
    assert "source_listing_id" not in json.dumps(v.auto_quotes)
    assert not city.mean_groups and (UNIT, "H") not in city.info and "H" in city.area_groups[AREA]


def test_unverified_baseline_stays_intact_then_replays_verified_ids_once(city, monkeypatch):
    [old] = save(city, [2000], at="2026-12-14T01:00:00Z")
    old.update(segment="entire_2br", reason="eligible")
    h = city.area_groups.pop(AREA)["H"]
    city.mean_groups[UNIT] = {"H": replace(h, rent=2000, independent_sample_count=1)}
    save(city, [2500, 3500, 6000])
    assert priced_city(city, "entire").mean_groups[UNIT]["H"].rent == 2000
    monkeypatch.setattr(target_quotes, "baseline", lambda *_: ({"H": [old]}, set()))
    audit = ns.ROOT_DIR / "baseline/shanghai/research.db"
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.touch()
    view = priced_city(city, "entire")
    assert view.mean_groups[UNIT]["H"].independent_sample_count == 3
    assert view.mean_groups[UNIT]["H"].rent == 4000 and view.auto_quotes["H"]["new_ids"] == 2
    assert city.mean_groups[UNIT]["H"].rent == 2000


def test_empty_expired_ambiguous_and_review_only_results_do_not_create_offers(city):
    save(city, [])
    empty = priced_city(city, "entire")
    assert not empty.mean_groups and empty.rent_version != city.rent_version
    assert empty.auto_quotes["H"]["status"] == "empty"
    save(city, [60000], area=150)
    pending = priced_city(city, "entire")
    assert pending.auto_quotes["H"]["needs_review"] and not pending.mean_groups
    save(city, [3000], at="2026-12-07T00:00:00Z")
    assert priced_city(city, "entire").rent_version == city.rent_version
    save(city, [3000])
    city.area_groups[AREA]["other"] = replace(city.area_groups[AREA]["H"], id="other")
    assert not priced_city(city, "entire").auto_quotes


def test_room_quotes_do_not_change_entire_or_inherit_its_area(city):
    save(city, [1900], mode="shared", area=15)
    assert not priced_city(city, "entire").mean_groups
    rooms = priced_city(city, "shared")
    selected, quotes, _, _ = select_rows(rooms, "any", "shared", "listing", "community_mean", 1)
    assert selected["H"].rent == 1900 and quotes["H"]["area_median"] is None


def test_precomputed_means_survive_empty_refresh_until_cutoff(city, monkeypatch):
    save(city, [3500, 4100], at="2026-12-13T01:00:00Z")
    [row] = rent_index.sync(city, "entire")
    assert row["origin"] == "lookup"
    with closing(ns.connect()) as db:
        assert db.execute("SELECT mean_rent,n FROM community_prices").fetchall() == [(3800, 2)]
    assert ns.lookup(city.cfg, "entire", dict(ROW, searchable=True), "fang", wait=True) == "priced"
    save(city, [])
    [prior] = rent_index.sync(city, "entire")
    assert (prior["origin"], prior["mean"], prior["observed_to"]) == ("retained", 3800, "2026-12-13")
    with monkeypatch.context() as m:
        m.setattr(rent_index, "include_quotes", lambda *a, **kw: pytest.fail("Rebuilt unchanged prices"))
        assert rent_index.sync(city, "entire") == [prior]
    monkeypatch.setattr(ns.time, "time", lambda: parse_instant("2026-12-27T01:00:00Z").timestamp())
    [expired] = rent_index.sync(city, "entire")
    assert expired["mean"] is None and expired["n"] == 0


def test_new_period_uses_fresh_standalone_quote(city):
    h = city.area_groups.pop(AREA)["H"]
    city.mean_groups[UNIT] = {
        "H": replace(h, rent=2000, independent_sample_count=1, observed_to=date(2026, 12, 1))
    }
    save(city, [3500, 4100])
    [row] = rent_index.sync(city, "entire")
    assert (row["mean"], row["n"], row["observed_from"]) == (3800, 2, "2026-12-15")
