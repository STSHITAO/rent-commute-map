"""Read public rental cards from the branded operator's list, without detail requests."""

import json
import re
from math import isfinite

from bs4 import BeautifulSoup


def _positive(value):
    if type(value) in (int, float) and isfinite(value) and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,8}(?:\.\d{1,4})?", value) and float(value) > 0:
        return float(value)
    return None


def _meethome_card(item):
    if not isinstance(item, dict):
        return None
    identifier = str(item.get("id", ""))
    rooms = str(item.get("fewRoom", ""))
    area, rent = _positive(item.get("area")), _positive(item.get("rentPrice"))
    name, district = item.get("estateName"), item.get("districtName")
    if (
        not re.fullmatch(r"[1-9]\d{0,24}", identifier)
        or not re.fullmatch(r"[1-9]\d?", rooms)
        or not area
        or not rent
        or str(item.get("rentType")) != "1"
        or not isinstance(name, str)
        or not name.strip()
        or not isinstance(district, str)
        or not district.strip()
        or re.search(r"电话|联系|微信|\d{7}", name + district)
    ):
        return None
    district = district.strip()
    # The brand's rent is a managed offering. Do not mix it with ordinary residential listings.
    # Its list omits the coordinate reference system, so no conversion is inferred here.
    return {
        "source_listing_id": identifier,
        "community_name": name.strip(),
        "district": district if district.endswith("区") else district + "区",
        "rental_type": "entire",
        "layout": rooms + "br",
        "area_sqm": area,
        "monthly_rent": rent,
        "listing_status": "active",
        "product": "managed",
    }


def parse_meethome(html, *, city, district, rooms, page, city_code):
    """All-city, all-layout public whole-rental list. Leave district and layout filtering to intake."""
    node = BeautifulSoup(html, "html.parser").select_one('script#__NEXT_DATA__[type="application/json"]')
    if node is None or not node.string:
        raise ValueError("Missing public Meethome list")
    try:
        data = json.loads(node.string)["props"]["pageProps"]
        params = data["handledParams"]
        cards = data["houseList"]
        if (
            not city_code
            or data["cityCode"] != city_code
            or str(params["type"]) != "1"
            or str(params.get("pageNum", 1)) != str(page)
            or not isinstance(cards, list)
        ):
            raise ValueError("Unexpected Meethome city, rent scope or page")
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError("Unexpected Meethome list format") from None
    return [_meethome_card(item) for item in cards]
