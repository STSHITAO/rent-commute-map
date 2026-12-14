"""Validate city, district and pricing unit for city-level list pages."""

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from backend.collection.adapters.fang import _card
from backend.collection.adapters.municipal import community_label
from backend.collection.cards import Card


def parse(html, city, code, room, page):
    soup = BeautifulSoup(html, "html.parser")
    if not soup.title or city not in soup.title.get_text() or "租" not in soup.title.get_text():
        raise ValueError("city_unverified")
    pat = r"/" + re.escape(code) + r"/house-(a0[0-9]+)"
    areas = {}
    for anchor in soup.select("a[href]"):
        hit = re.fullmatch(pat + "/", anchor["href"])
        label = anchor.get_text(strip=True)
        if hit and label and len(label) < 16:
            areas[hit[1]] = label
    cards = soup.select("dl.list dd.info.rel")
    if not cards:
        raise ValueError("no_cards")
    rows = []
    for item in cards:
        for link in item.select("p.gray6.mt12 a[href]"):
            hit = re.match(pat + r"(?![0-9])", urlsplit(link["href"]).path)
            if not hit or hit[1] not in areas:
                continue
            raw = _card(item, code, hit[1], areas[hit[1]])
            if (
                raw
                and (room is None or raw["layout"] == str(room) + "br")
                and 2 <= raw["area_sqm"] <= 2000
                and 10 <= raw["monthly_rent"] <= 1000000
            ):
                raw["community_name"] = community_label(raw["community_name"])
                try:
                    card = Card(**raw, price_type="listing")
                except ValueError:
                    continue
                rows.append(card.model_dump(exclude={"lat", "lng", "coord_type"}))
            break
    return dict(cards=len(cards), rows=rows, districts=len(areas), page=page, room=room)


def stop_on_response(status):
    # Never follow redirections or continue a city sweep after a verification response.
    return 300 <= status < 400 or status in (401, 403, 429, 503)
