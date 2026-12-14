import json

import pytest

from backend.collection.adapters.government import parse_shanghai, shanghai_form


def test_public_form_only_submits_the_registered_list():
    from backend.collection.client import public_form

    url = "https://zfzl.fgj.sh.gov.cn/HouseInfo/getHouseInfo"
    spec = dict(method="POST", adapter="government:shanghai", first=url, next=url)
    assert public_form(spec, url, "浦东新区", 1, 2)["pageNo"] == "2"
    assert public_form({"method": "GET"}, url, "浦东新区", 1, 1) is None
    with pytest.raises(ValueError, match="endpoint"):
        public_form(dict(spec, next=url + "-other"), url, "浦东新区", 1, 2)


def response(*rows, page=1):
    return json.dumps({"errorCode": 1, "dataInfo": {"page": {"currentPage": page}, "info": rows}})


def test_shanghai_only_keeps_public_fields_and_observed_scope():
    form = shanghai_form(district="浦东新区", rooms=2, page=2)
    assert (form["regionName"], form["houserType"], form["pageNo"], form["rentType"]) == (
        "浦东",
        "2",
        "2",
        "整租",
    )
    row = dict(
        houseID="1123456",
        communityName="测试苑",
        area="64.50",
        price="4200.00",
        regionName="浦东",
        roomType="2",
        rentType="整租",
        contactname="unused",
        contactNum="unused",
        communityAddress="unused",
        detailWeb="unused",
    )
    data = response(
        row,
        dict(row, roomType="0"),
        dict(row, rentType="0"),
        dict(row, regionName="黄浦"),
        dict(row, area="0"),
        dict(row, communityName=None),
        dict(row, price="面议"),
        dict(row, houseID=None),
        page=2,
    )
    result = parse_shanghai(data, city="shanghai", district="浦东新区", rooms=2, page=2)
    assert (
        result
        == [
            dict(
                city="shanghai",
                district="浦东新区",
                source_listing_id="1123456",
                community_name="测试苑",
                area_sqm=64.5,
                monthly_rent=4200.0,
                rental_type="entire",
                product="housing_candidate",
                layout="2br",
                listing_status="active",
            )
        ]
        + [None] * 7
    )


def test_shanghai_detects_wrong_page_or_city_before_accepting_cards():
    scope = dict(city="shanghai", district="浦东新区", rooms=1, page=1)
    assert parse_shanghai(response(), **scope) == []
    with pytest.raises(ValueError, match="PAGE_MISMATCH"):
        parse_shanghai(response(page=2), **scope)
    with pytest.raises(ValueError, match="INVALID_SCOPE"):
        parse_shanghai(response(), **dict(scope, city="nanjing"))
    with pytest.raises(ValueError, match="UNAVAILABLE"):
        parse_shanghai('{"errorCode":0}', **scope)
