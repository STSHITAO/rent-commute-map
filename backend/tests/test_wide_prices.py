"""Unrestricted-mode list projection and independent compound validation."""

import json

import pytest

from backend.collection.adapters.government import parse_shanghai, shanghai_form
from backend.collection.paths import PLAN
from backend.collection.plans import jobs, plans


def test_unrestricted_jobs_keep_price_unit():
    for city, scope in plans(PLAN).items():
        for source in scope["sources"]:
            entries = list(jobs(city, scope, source))
            assert entries and all(rooms is None for _, _, rooms, _ in entries)
            assert all(p["sources"][source]["requested_mode"] in {"entire", "shared"} for p, *_ in entries)
    assert shanghai_form(district="徐汇区", page=2, rooms=None)["houserType"] == ""
    card = dict(
        regionName="徐汇",
        roomType="5",
        rentType="整租",
        houseID=1234,
        area=192,
        price=14000,
        communityName="示例园",
    )
    html = json.dumps(
        dict(errorCode=1, dataInfo=dict(page=dict(currentPage=2), info=[card, dict(card, rentType="按间")]))
    )
    result = parse_shanghai(html, city="shanghai", district="徐汇区", rooms=None, page=2)
    assert result[0]["layout"] == "5br" and result[1] is None
    with pytest.raises(ValueError, match="MISMATCH"):
        parse_shanghai(html, city="shanghai", district="徐汇区", rooms=None, page=1)


def test_spatial_holdout_and_low_n_separation():
    pytest.importorskip("scipy")
    from backend.collection.estimation import Market, estimate, linked_to

    base = dict(
        city="c",
        district="a",
        community_id="target",
        segment="entire_3br",
        lat=32.0,
        lng=118.0,
        n=2,
        median=2000.0,
        area_median=90.0,
        start="1",
        end="2",
    )
    others = [dict(base, community_id=str(i), median=3000, lat=32.0 + i / 1000) for i in range(1, 5)]
    market = Market(
        [
            base,
            *others,
            dict(base, community_id="bad", segment="shared", median=1),
            dict(base, community_id="outside", district="b", median=1),
        ]
    )
    local = market.predict(base, base["segment"])
    assert set(local["ids"]) == set("1234") and local["support_n"] == 8
    assert estimate(None, local, "entire") == (3000, "area_reference")
    assert estimate(base, local, "entire") == (2333.33, "shrunk")
    assert estimate(base, None, "entire") == (2000, "thin_observed")
    assert market.predict(base, "shared") is None
    assert market.predict(dict(base, lat=32.5), base["segment"]) is None
    assert linked_to(["1"], {"1": {"2"}, "2": {"1", "3"}}) == {"1", "2", "3"}
