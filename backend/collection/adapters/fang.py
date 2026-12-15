"""Fang district list parsing with strict district link checks."""

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup


def _card(info, city_code, area_code, district, *, all_layouts=False):
    link = info.select_one("p.title a[href]")
    terms = info.select_one("p.font15")
    price = info.select_one(".moreInfo span.price")
    area_link = info.select_one(f'p.gray6.mt12 a[href*="/{city_code}/house-{area_code}"]')
    community = info.select_one(
        f'p.gray6.mt12 a[href*="/{city_code}/house-xm"], p.gray6.mt12 a[href*="/{city_code}/house/kw"]'
    )
    if not all((link, terms, price, area_link, community)):
        return None
    # The district link may continue into a business-area token (e.g. -b...), not just a slash.
    prefix = re.escape(f"/{city_code}/house-{area_code}")
    if not re.search(prefix + r"(?!\d)", urlsplit(area_link["href"]).path):
        return None
    key = re.fullmatch(rf"/{re.escape(city_code)}/chuzu/(\d+_\d+_\d+)\.htm", urlsplit(link["href"]).path)
    fields = terms.get_text("", strip=True).split("|")
    if not key or len(fields) < 3 or fields[0] != "整租":
        return None
    pattern = r"([1-9]\d*)室(?:\d+厅)?" if all_layouts else r"([12])室(?:\d+厅)?"
    rooms = re.fullmatch(pattern, fields[1])
    sqm = re.fullmatch(r"(\d+(?:\.\d+)?)㎡", fields[2])
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)元/月", price.parent.get_text("", strip=True))
    name = community.get_text(strip=True)
    if not all((rooms, sqm, rent, name)) or re.search(r"\d{7}|电话|微信|联系", name):
        return None
    return {
        "source_listing_id": key[1],
        "community_name": name,
        "district": district,
        "rental_type": "entire",
        "layout": rooms[1] + "br",
        "area_sqm": float(sqm[1]),
        "monthly_rent": float(rent[1]),
        "listing_status": "active",
    }


def parse(html: str, **scope) -> list[dict | None]:
    """One slot per listing. Preserve parse failures in the raw card denominator."""
    page = BeautifulSoup(html, "html.parser")
    return [_card(card, **scope) for card in page.select("dl.list dd.info.rel")]
