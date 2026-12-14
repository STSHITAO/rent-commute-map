import json

import pytest

from backend.collection.adapters.brand import parse_meethome


def _html(**changes):
    row = dict(
        id=101,
        estateName="示例小区",
        districtName="鼓楼",
        rentType=1,
        fewRoom=2,
        area=36.5,
        rentPrice=2280,
        latitude=32,
        longitude=118,
        unrelated="omit",
    )
    state = dict(
        cityCode="nj",
        handledParams={"type": "1"},
        houseList=[
            row,
            {**row, "id": 102, "districtName": "玄武", "fewRoom": 3},
            {**row, "rentType": 2},
            {**row, "rentPrice": "起价"},
            None,
        ],
    )
    data = json.dumps({"props": {"pageProps": {**state, **changes}}})
    return '<script type="application/json" id="__NEXT_DATA__">' + data + "</script>"


def test_brand_cards_preserve_denominator_and_separate_product():
    cards = parse_meethome(_html(), city="nanjing", district="鼓楼区", rooms=None, page=1, city_code="nj")
    assert cards[0] == dict(
        source_listing_id="101",
        community_name="示例小区",
        district="鼓楼区",
        rental_type="entire",
        layout="2br",
        area_sqm=36.5,
        monthly_rent=2280,
        listing_status="active",
        product="managed",
    )
    assert cards[1]["district"] == "玄武区" and cards[1]["layout"] == "3br"
    assert cards[2:] == [None] * 3


def test_meethome_rejects_non_list_or_wrong_page():
    for html in (
        "<html>login</html>",
        _html(cityCode="sh"),
        _html(handledParams={"type": "2"}),
        _html(handledParams={"type": "1", "pageNum": 2}),
    ):
        with pytest.raises(ValueError):
            parse_meethome(html, city="nanjing", district="鼓楼区", rooms=None, page=1, city_code="nj")
