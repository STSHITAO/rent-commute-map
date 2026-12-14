"""Check city, page and real card scope independently of search parameters."""

import pytest

from backend.collection.adapters.extra import parse_leyoujia

CITY = """
<span class="pages-tits">南京</span><a href="https://nanjing.leyoujia.com">南京</a>
<a href="https://shenzhen.leyoujia.com">深圳</a>
<p class="area-sup"><a href="/zf/a1/">鼓楼</a><a href="/zf/a7/">江宁</a></p>
<div class="jjs-new-page"><span class="current">1</span></div>"""
CARD = """
<li class="item clearfix">
<div class="text">
<p class="tit"><a houseid="12345678">鼓楼一室</a></p>
<p class="attr"><span>2室1厅1卫</span><span>朝东</span><span>建筑面积63.5㎡</span></p>
<p class="attr"><span><a href="/xq/detail/1357">甲乙苑</a></span>
<span><a href="/zf/a7/">江宁</a>-<a href="/zf/a7q12/">某街道</a></span></p>
</div>
<div class="price"><p class="sup"><span>2360</span>元/月</p><p class="sub">整租 | 押一付三</p></div>
</li>"""


def parse(html):
    return parse_leyoujia(html, city="nanjing", district="鼓楼区", rooms=1, page=1)


def test_leyoujia_does_not_force_requested_district_or_layout():
    assert parse(CITY + CARD) == [
        dict(
            source_listing_id="12345678",
            community_name="甲乙苑",
            district="江宁区",
            rental_type="entire",
            layout="2br",
            area_sqm=63.5,
            monthly_rent=2360,
            listing_status="active",
            product="unknown",
        )
    ]
    assert parse(CITY + CARD.replace("整租", "合租"))[0]["rental_type"] == "shared"
    assert parse("<title>请登录</title>") == []


def test_leyoujia_rejects_unverified_fields_and_wrong_city_or_page():
    assert (
        parse(
            CITY
            + CARD.replace("江宁", "鼓楼")
            + CARD.replace("整租 | ", "")
            + CARD.replace("元/月", "元/天")
            + CARD.replace("houseid", "other")
        )
        == [None] * 4
    )
    with pytest.raises(ValueError, match="CITY"):
        parse(CITY.replace("南京", "深圳", 1) + CARD)
    with pytest.raises(ValueError, match="PAGE"):
        parse(CITY.replace(">1<", ">2<") + CARD)
