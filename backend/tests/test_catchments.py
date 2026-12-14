"""Offline public-list projections and price-unit / spatial separation."""

import json

import pytest
from bs4 import BeautifulSoup

from backend.collection.adapters.government import parse_shanghai_room, shanghai_room_form
from backend.collection.adapters.local import parse_house365
from backend.collection.adapters.municipal import municipal_card
from backend.collection.client import clean
from backend.collection.plans import jobs, plans
from backend.collection.samples import focus, nearby, rent_table, resolved, segment, separate


def test_target_fields_are_validated_before_area_assignment():
    from pathlib import Path

    from backend.collection.adapters.core import parse_municipal
    from backend.collection.client import public_form

    scopes = plans(Path("config/collection/catchment_targets.yaml"))
    p, _, rooms, n = next(jobs("nanjing", scopes["nanjing"], "njzl"))
    spec = p["sources"]["njzl"]
    assert "_d-6_d1-64_h-1" in spec["first"].format(rooms=rooms)
    with pytest.raises(ValueError, match="neighborhood"):
        parse_municipal(
            '<div data-fname="d1"><a class="btn-active-filter active" data-index="64">其他街道</a></div>',
            city="nanjing",
            district="栖霞区",
            rooms=rooms,
            page=n,
            **spec["params"],
        )
    p, _, rooms, n = next(jobs("shanghai", scopes["shanghai"], "shzfzl"))
    spec = p["sources"]["shzfzl"]
    data = public_form(spec, spec["first"], p["district"], rooms, n)
    assert data["projectName"] == "紫晶南园" and data["rentType"] == "按间"


def test_same_listing_is_counted_once_after_project_resampling():
    from backend.collection.linkage import latest

    old = quote("same", "per_room", 1100)
    new = dict(old, monthly_rent=1000, observed_at="2025-01-02T02:00:00Z")
    assert latest([new, old]) == [new]
    assert separate(latest([new, old]))["per_room"]["median"] == 1000


def test_room_form_and_four_bedroom_quote():
    form = shanghai_room_form(district="浦东新区", rooms=None, page=2)
    assert (form["regionName"], form["pageNo"], form["rentType"], form["houserType"]) == (
        "浦东",
        "2",
        "按间",
        "",
    )
    card = dict(
        regionName="浦东",
        roomType="4",
        rentType="按间",
        houseID=1234,
        area="12.1",
        price=1900,
        communityName="示例园",
        contact="omit",
    )
    payload = json.dumps(
        dict(
            errorCode=1,
            dataInfo=dict(
                page=dict(currentPage=2),
                info=[card, dict(card, rentType="整租"), dict(card, regionName="徐汇")],
            ),
        )
    )
    row, wrong, other = parse_shanghai_room(payload, city="shanghai", district="浦东新区", rooms=None, page=2)
    assert row["layout"] == "4br" and row["monthly_rent"] == 1900 and "contact" not in row
    assert wrong is None and other is None
    plan = dict(
        city="shanghai",
        city_label="上海",
        district="浦东新区",
        sources={"s": {"requested_mode": "shared", "product": "housing_candidate"}},
    )
    assert clean(row, plan, "s", "2025-01-02T01:00:00Z")["layout"] == "4br"
    with pytest.raises(ValueError, match="outside_mode"):
        clean(dict(row, rental_type="entire"), plan, "s", "2025-01-02T01:00:00Z")
    plan["sources"]["s"].pop("requested_mode")
    with pytest.raises(ValueError, match="outside_layout"):
        clean(row, plan, "s", "2025-01-02T01:00:00Z")


def test_partial_has_no_area_conversion_or_invented_layout():
    html = """<div class="district"><span class="location">测试苑</span><b>玄武区</b></div>
    <div class="li_info"><span class="mb15">ID：123456</span></div>
    <div><i class="price_num">900</i>元/月</div>
    <div class="infos"><b class="fs14">94.42㎡</b><b class="fs14">三居室</b></div>
    <div class="labels"><span class="label">分租</span></div>"""
    node = BeautifulSoup(html, "html.parser")
    assert municipal_card(node) is None
    assert municipal_card(node, shared=True)["area_sqm"] == 94.42
    assert municipal_card(node, shared=True)["layout"] == "3br"
    assert municipal_card(BeautifulSoup(html.replace("三居室", ""), "html.parser"), shared=True) is None


def test_query_and_selected_filter():
    cfg = plans()
    p, folder, rooms, n = next(jobs("nanjing", cfg["nanjing"], "house365"))
    assert "shared" in folder and rooms is None and n == 1
    assert "d6-r2-x1" in p["sources"]["house365"]["first"]
    html = '<a class="z-filter-this">江宁区</a><a class="z-filter-this">住宅</a><a class="z-filter-this">整租</a><div class="z-list-item"></div>'
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        parse_house365(html, city="nanjing", district="江宁区", rooms=None, page=1, shared=True)


def quote(key, unit="shared", price=1200, confidence="single"):
    r = dict(
        city="test",
        district="测试区",
        community_id="c1",
        name="花园",
        layout="2br",
        source_id="feed",
        family="feed",
        listing_status="active",
        source_listing_id=key,
        monthly_rent=price,
        area_sqm=20.0,
        pricing_unit=unit,
        rental_type="entire" if unit == "entire" else "shared",
        coord_confidence=confidence,
        coordinate_source="osm",
        lat=32.0,
        lng=118.0,
        new_id=1,
        observed_at="2025-01-02T01:00:00Z",
        reason="eligible",
    )
    r["segment"] = segment(r)
    return r


def test_multi_anchor_union_and_price_units():
    rows = [
        quote("1"),
        quote("2", "entire", 3300),
        quote("3", "partial", 1250),
        quote("4", "per_room", 1600),
        quote("5", confidence="tentative"),
    ]
    centers = [
        dict(osm="node/1", category="work", lat=32.0, lng=118.0),
        dict(osm="node/2", category="campus", lat=32.001, lng=118.0),
        dict(osm="node/3", category="work", lat=33.0, lng=118.0),
    ]
    hits = nearby(rows, centers, 3)
    assert len(hits) == 8 and len(focus(rows)) == 4
    assert rows[-1]["distance_m"] is None and rows[0]["nearest"] == "node/1"
    assert all(r["near_campus"] and r["near_work"] for r in focus(rows))
    assert resolved(focus(rows))[0] == []
    assert {x["segment"]: x["median"] for x in rent_table(focus(rows))} == {
        "shared": 1200,
        "entire_2br": 3300,
        "partial": 1250,
        "per_room": 1600,
    }
    assert separate(focus(rows))["shared"]["ids"] == 1
