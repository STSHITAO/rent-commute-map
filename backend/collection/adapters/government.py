"""Pure projections of public municipal rental list responses. No network access."""

import json
import math
import re

from backend.collection.adapters.municipal import community_label

SHANGHAI_PORTAL = "https://zfzl.fgj.sh.gov.cn/information/information.html"
SHANGHAI_LIST = "https://zfzl.fgj.sh.gov.cn/HouseInfo/getHouseInfo"


def _region(district):
    # The official form sends the visible option, including the shortened Pudong label.
    return "浦东" if district == "浦东新区" else district.removesuffix("区")


def shanghai_form(*, district, rooms, page):
    """Fields used by the portal's information.js when submitting a whole-unit search."""
    if (rooms is not None and rooms not in (1, 2)) or page < 1 or not _region(district):
        raise ValueError("SHANGHAI_INVALID_SCOPE")
    return {
        "projectName": "",
        "pageNo": str(page),
        "houseResourceType": "",
        "regionName": _region(district),
        "priceleast": "",
        "pricemax": "",
        "arealeast": "",
        "areamax": "",
        "rentType": "整租",
        "houserType": "" if rooms is None else str(rooms),
        "fitment": "",
        "order": "1",
        "asc": "1",
    }


def _positive(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(value)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def shanghai_room_form(*, district, rooms, page):
    return dict(shanghai_form(district=district, rooms=1, page=page), rentType="按间", houserType="")


def parse_shanghai_room(html, *, city, district, rooms, page):
    return parse_shanghai(html, city=city, district=district, rooms=None, page=page, shared=True)


def _shanghai_card(row, district, rooms, shared=False):
    if not isinstance(row, dict):
        return None
    if row.get("regionName") not in {district, _region(district)} or row.get("rentType") != (
        "按间" if shared else "整租"
    ):
        return None
    if shared or rooms is None:
        rooms = str(row.get("roomType"))
        if not re.fullmatch(r"[1-9]\d*", rooms):
            return None
    if str(row.get("roomType")) != str(rooms):
        return None
    listing = str(row.get("houseID"))
    name = row.get("communityName")
    if not isinstance(name, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", listing):
        return None
    name = community_label(name)
    if (
        not re.fullmatch(r"[\w·()（）\- ]{2,64}", name)
        or name.lower() in {"null", "none", "暂无", "未知"}
        or re.search(r"电话|联系|微信|\d{7}|\d+(?:室|单元|幢|栋)", name)
    ):
        return None
    area, price = _positive(row.get("area")), _positive(row.get("price"))
    if not area or not price:
        return None
    # Never use an address or contact field as a fallback for a missing public project name.
    return dict(
        city="shanghai",
        district=district,
        source_listing_id=listing,
        community_name=name,
        layout=str(rooms) + "br",
        rental_type="shared" if shared else "entire",
        area_sqm=area,
        monthly_rent=price,
        listing_status="active",
        product="housing_candidate",
    )


def parse_shanghai(html, *, city, district, rooms, page, shared=False):
    """One output per list position. Unknown mode, room count or district stays rejected."""
    if city != "shanghai" or (not shared and rooms not in (None, 1, 2)) or page < 1:
        raise ValueError("SHANGHAI_INVALID_SCOPE")
    body = json.loads(html)
    if not isinstance(body, dict) or str(body.get("errorCode")) != "1":
        raise ValueError("SHANGHAI_LIST_UNAVAILABLE")
    data = body.get("dataInfo")
    if not isinstance(data, dict) or not isinstance(data.get("info"), list):
        raise ValueError("SHANGHAI_INVALID_LIST")
    paging = data.get("page")
    if not isinstance(paging, dict) or str(paging.get("currentPage")) != str(page):
        raise ValueError("SHANGHAI_PAGE_MISMATCH")
    return [_shanghai_card(row, district, rooms, shared=shared) for row in data["info"]]
