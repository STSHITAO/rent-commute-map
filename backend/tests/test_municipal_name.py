"""Offline fixtures for the public keyword search."""

from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote

import pytest

from backend.collection.adapters.municipal_name import fetch, parse


def search(cards, page=1):
    html = '<form id="searchHouseForm" data-fname="kw"><input id="keywords" value="甲园"></form>'
    for key, value in {"d": 4, "r": 1, "ru": 1, "h": 0, "p": page}.items():
        if value is not None:
            html += (
                f'<div data-fname="{key}"><b class="btn-active-filter active" data-index="{value}"></b></div>'
            )
    return html + cards


def card(name, district="鼓楼区", mode="整租"):
    return f"""
        <div class="li cl lh1">
            <div class="district"><b class="location">{name}</b><b>{district}</b></div>
            <div class="li_info"><div class="mb15">ID：777<span>忽略</span></div></div>
            <div class="infos"><b class="fs14">52㎡</b><b class="fs14">三居室</b></div>
            <div class="labels"><b class="label">{mode}</b></div>
            <b><span class="price_num">2400</span>元/月</b>
        </div>"""


def test_targeted_list():
    html = search(
        card("甲园2栋")
        + card("甲园东区")
        + card("甲园二期")
        + card("甲园", "玄武区")
        + card("甲园", mode="分租"),
        page=2,
    )
    session = Mock()
    session.get.return_value = SimpleNamespace(status_code=200, content=html.encode())
    rows = fetch(session, "鼓楼区", "甲园", page=2)
    assert session.trust_env is False
    assert unquote(session.get.call_args.args[0]).endswith("/rent/houselist/kw-甲园_r-1_d-4_ru-1_p-2")
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert rows[0] == dict(
        source_listing_id="777",
        community_name="甲园",
        district="鼓楼区",
        rental_type="entire",
        layout="3br",
        area_sqm=52.0,
        monthly_rent=2400.0,
        listing_status="active",
    )
    assert rows[1:] == [None] * 4


def test_verified_empty():
    html = search("没有找到相关房源，建议您换个搜索条件试试", page=None)
    assert parse(html, "鼓楼区", "甲园", 1, 4) == []


@pytest.mark.parametrize(
    "html",
    [
        "验证码",
        search(""),
        search(card("甲园"), page=2),
        search(card("甲园")).replace('value="甲园"', 'value=""'),
        search(card("甲园")).replace('data-index="4"', 'data-index="5"'),
        search(card("甲园")).replace('data-fname="ru"', 'data-fname="x"'),
    ],
)
def test_reject_unverified_response(html):
    with pytest.raises(ValueError):
        parse(html, "鼓楼区", "甲园", 1, 4)


def test_invalid_query_and_block():
    session = Mock()
    with pytest.raises(ValueError):
        fetch(session, "鼓楼区", "甲园_d-1")
    session.get.assert_not_called()
    session.get.return_value.status_code = 429
    with pytest.raises(ValueError, match="HTTP 429"):
        fetch(session, "鼓楼区", "甲园")
    session.get.assert_called_once()
