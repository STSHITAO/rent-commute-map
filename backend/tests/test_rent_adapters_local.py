"""Offline selection and field tests for public search-result cards."""

import pytest

from backend.collection.adapters.local import parse_haofang, parse_house365, parse_njshjf

FILTERS = """
<a class="z-filter-this">鼓楼区</a><a class="z-filter-this">住宅</a>
<a class="z-filter-this">整租</a><span class="z-select-val hux_val">一室</span>
<li class="pagination__item on">2</li>"""
CARD = """
<div class="z-list-item">
 <div class="z-list-item-title"><a house-id="23456789">整租 · 内容不保留</a></div>
 <div class="z-list-type-box">1 室 1 厅<span>|</span>42.5㎡<span>|</span>东</div>
 <div class="z-list-address"><span><a>甲花园二期</a></span><span class="subway_tips">忽略</span></div>
 <div class="z-list-price"><div><span>2350</span>元/月</div></div>
</div>"""


def parse(html):
    return parse_house365(html, city="nanjing", district="鼓楼区", rooms=1, page=2)


def test_house365_preserves_denominator_and_only_listing_fields():
    rows = parse(FILTERS + CARD + CARD.replace("元/月", "元/㎡/天") + CARD.replace("42.5㎡", "未知"))
    assert rows == [
        dict(
            source_listing_id="23456789",
            community_name="甲花园二期",
            district="鼓楼区",
            rental_type="entire",
            layout="1br",
            area_sqm=42.5,
            monthly_rent=2350,
            listing_status="active",
            product="residential",
        ),
        None,
        None,
    ]
    assert parse(FILTERS + CARD.replace("<a>甲花园二期</a>", "乙苑"))[0]["community_name"] == "乙苑"
    assert parse(FILTERS + CARD.replace("整租", "合租"))[0]["rental_type"] == "shared"
    assert parse("<title>请登录</title>") == []


@pytest.mark.parametrize(
    "old,new", [("住宅", "写字楼"), ("鼓楼区", "玄武区"), ("整租", "合租"), ("一室", "二室"), (">2<", ">1<")]
)
def test_house365_rejects_changed_filter_or_fallback_page(old, new):
    with pytest.raises(ValueError, match="HOUSE365_"):
        parse(FILTERS.replace(old, new) + CARD)


def test_haofang_whole_unit_unproven_and_direction_not_a_community():
    html = """
    <div class="regol"><a class="select" href="/nj/zufang/gulou-d1-e2.html">鼓楼区</a></div>
    <div class="morebox_li_contain type"><span data-value="d1">住宅</span></div>
    <li class="house-list personal-list" data-id="31415" data-page="0">
       <div class="type-top"><span class="house-span">2室1厅</span><span class="house-span">64㎡</span>
       <span class="house-span">乙苑</span></div>
       <div class="price-div"><div class="price"><b>2800</b><span>元/月</span></div></div>
    </li>"""
    params = dict(city="nanjing", district="鼓楼区", rooms=2, page=1)
    (row,) = parse_haofang(html, **params)
    assert (row["community_name"], row["layout"], row["area_sqm"]) == ("乙苑", "2br", 64)
    assert (row["product"], row["rental_type"]) == ("residential", "unknown")
    assert parse_haofang(html.replace("乙苑", "南北"), **params) == [None]
    with pytest.raises(ValueError, match="PAGE"):
        parse_haofang(html, **{**params, "page": 2})


def test_njshjf_gets_district_only_from_property_address():
    html = """
    <ul class="ul-houseinfo"><li class="item"><div class="con">
      <div class="txt"><div class="tit"><a href="chuzhudetail_123456">鼓楼整租</a></div></div>
      <div class="address"><span class="add-g">丙苑</span>秦淮区- 丙苑</div>
      <div class="info"><span>2室1厅</span><span>62.7㎡</span></div>
      <div class="introducer">鼓楼</div>
      <div class="price"><p>2300<em>元/月</em></p><p>面议</p></div>
    </div></li></ul>
    <div class="pageNavigation"><span class="current">1</span></div>"""
    params = dict(city="nanjing", district="鼓楼区", rooms=2, page=1)
    (row,) = parse_njshjf(html, **params)
    assert (row["district"], row["monthly_rent"], row["community_name"]) == ("秦淮区", 2300, "丙苑")
    assert (row["rental_type"], row["product"]) == ("unknown", "unknown")
    assert parse_njshjf(html.replace("秦淮区-", ""), **params) == [None]
    with pytest.raises(ValueError, match="PAGE"):
        parse_njshjf(html, **{**params, "page": 2})
