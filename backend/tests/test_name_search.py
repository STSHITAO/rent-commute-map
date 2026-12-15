"""Offline: public name scopes, cache boundaries, price comparisons and loopback guard."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.app.config.city_config import CityConfigRegistry
from backend.collection import name_search as ns
from backend.collection.adapters.shanghai_name import fetch
from backend.collection.target_quotes import compare, include_quotes


HOME = dict(
    community_id="home", district="黄浦区", name="甲花园", searchable=True, baseline_n=0, baseline_mean=None
)
AT = "2026-12-15T01:00:00Z"


def card(key="81201", rent=5000, **more):
    return dict(
        dict(
            source_listing_id=key,
            community_name="甲花园",
            district="黄浦区",
            listing_status="active",
            layout="2br",
            rental_type="entire",
            monthly_rent=rent,
            area_sqm=68,
        ),
        **more,
    )


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.setattr(ns, "ROOT_DIR", tmp_path)
    return CityConfigRegistry.load()["shanghai"]


def test_no_false_neighborhood_or_product_match(cfg):
    cards = [
        None,
        card(district="静安区"),
        card(community_name="甲花园二期"),
        card(rental_type="shared"),
        card("8812", layout="3br"),
        card("8813", product="office"),
    ]
    p = ns.project(cfg, "entire", HOME, "shzfzl", cards, AT)
    q = compare(cfg, HOME, [p], [], set())
    assert (q["cards"], q["quoted_n"], q["quoted_mean"]) == (6, 1, 5000)
    assert not q["needs_review"]
    assert (
        compare(cfg, HOME, [ns.project(cfg, "entire", HOME, "shzfzl", [], AT)], [], set())["quoted_mean"]
        is None
    )


def test_merge_only_verified_baseline_and_never_count_same_id_twice(cfg):
    one = ns.project(cfg, "entire", HOME, "shzfzl", [card()], AT)["rows"][0]
    one.update(reason="eligible", segment="entire_2br")
    home = dict(HOME, baseline_n=1, baseline_mean=5000)
    a = ns.project(cfg, "entire", home, "shzfzl", [card(), card("82", 3000)], AT)
    b = ns.project(cfg, "entire", home, "fang", [card("84", 3000), card("85", 4000)], AT)
    q = compare(cfg, home, [a, b], [one], set())
    assert (q["status"], q["new_ids"], q["quoted_n"], q["quoted_mean"]) == ("merged", 3, 3, 4000)
    conflict = ns.project(cfg, "entire", home, "shzfzl", [card(rent=3700), card("82", 3000)], AT)
    checked = compare(cfg, home, [conflict], [one], set())
    assert (checked["quoted_n"], checked["quoted_mean"], checked["conflicts"]) == (1, 3000, 1)
    for prior in [[], [dict(one, observed_at="2026-09-30T01:00:00Z")]]:
        q = compare(cfg, home, [b], prior, set())
        assert (q["status"], q["new_ids"], q["quoted_mean"]) == ("target", None, 3500)
    assert compare(cfg, HOME, [b], [], {"shanghai:fang:84"})["quoted_n"] == 1


def test_cache_mode_and_throttle_do_not_replay_requests(cfg, monkeypatch):
    fake = Mock(return_value=[card()])
    monkeypatch.setitem(ns.FETCHERS, "shanghai_name", fake)
    assert ns.lookup(cfg, "entire", HOME, "shzfzl") == "done"
    assert ns.lookup(cfg, "entire", HOME, "shzfzl") == "cached"
    assert ns.lookup(cfg, "entire", dict(HOME, name="乙花园"), "shzfzl") == "busy"
    assert ns.lookup(cfg, "shared", HOME, "shzfzl") == "busy"
    assert ns.lookup(cfg, "entire", dict(HOME, searchable=False), "shzfzl") == "unsupported"
    assert fake.call_count == 1 and fake.call_args.args[1:] == ("黄浦区", "甲花园")
    assert include_quotes(cfg, "entire", [dict(HOME)])[0]["mean"] == 5000
    assert include_quotes(cfg, "shared", [dict(HOME)])[0]["mean"] is None
    future = datetime.now(timezone.utc).timestamp() + 86401
    monkeypatch.setattr(ns.time, "time", lambda: future)
    assert not ns.pages("shanghai", "entire", [HOME])


def test_empty_results_do_not_erase_prices(cfg, monkeypatch):
    fake = Mock(return_value=[])
    monkeypatch.setitem(ns.FETCHERS, "shanghai_name", fake)
    home = dict(HOME, baseline_mean=4000, baseline_n=2)
    assert ns.lookup(cfg, "entire", home, "shzfzl") == "done"
    include_quotes(cfg, "entire", [home])
    assert home["mean"] == 4000 and home["n"] == 2 and home["lookup"]["status"] == "empty"


def test_shanghai_scoped_post_and_redirect_rejected():
    session = Mock()
    session.post.return_value = Mock(
        status_code=200, content=b'{"errorCode":"1","dataInfo":{"info":[],"page":{"currentPage":1}}}'
    )
    assert fetch(session, "黄浦区", "甲花园") == []
    kwargs = session.post.call_args.kwargs
    assert not kwargs["allow_redirects"] and not session.trust_env
    assert kwargs["data"]["projectName"] == "甲花园" and kwargs["data"]["regionName"] == "黄浦"
    assert kwargs["data"]["rentType"] == "整租" and kwargs["data"]["houserType"] == ""
    session.post.return_value.status_code = 302
    with pytest.raises(ValueError):
        fetch(session, "黄浦区", "甲花园")


def test_cannot_submit_an_external_name_or_trigger_cross_origin(cfg, monkeypatch):
    pytest.importorskip("scipy")
    from fastapi import HTTPException
    from web_demo import lookup

    body = SimpleNamespace(city="shanghai", rental_type="entire")
    request = SimpleNamespace(
        headers={}, url=SimpleNamespace(hostname="127.0.0.1", netloc="127.0.0.1:8787", scheme="http")
    )
    city = SimpleNamespace(cfg=cfg)
    monkeypatch.setattr(lookup, "shortlist", lambda *args: dict(items=[dict(HOME)]))
    fake = Mock(return_value="done")
    monkeypatch.setattr(ns, "lookup", fake)
    with pytest.raises(HTTPException) as error:
        lookup.check_one(request, body, city, [], "home")
    assert error.value.status_code == 403
    request.headers["origin"] = "http://127.0.0.1:8787"
    with pytest.raises(HTTPException):
        lookup.check_one(request, body, city, [], "https://not-a-community")
    fake.assert_not_called()
    lookup.check_one(request, body, city, [], "home")
    assert fake.call_count == 2


def test_public_homes_are_searchable_even_when_unpriced():
    pytest.importorskip("scipy")
    from backend.app.demo_data import residential_places

    h = SimpleNamespace(id="H", name="甲花园", district="黄浦区", point="p")
    index = SimpleNamespace(area_groups={1: {"H": h}}, groups={}, mean_groups={})
    places = residential_places(index)
    assert len(places) == 1 and places[0]["aliases"] == ["黄浦区甲花园"] and places[0]["point"] == "p"
