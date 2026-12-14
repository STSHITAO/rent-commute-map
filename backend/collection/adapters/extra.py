"""Extract structured fields from a public Leyoujia city list, without following card links."""

import re

from bs4 import BeautifulSoup


def _leyoujia_card(card, areas):
    heading = card.select_one(".text .tit a[houseid]")
    terms = card.select_one(".text .attr")
    community = card.select_one('.text .attr a[href^="/xq/detail/"]')
    area_links = [a for a in card.select(".text .attr a[href]") if a["href"] in areas]
    price = card.select_one(".price .sup")
    label = card.select_one(".price .sub")
    if not (heading and terms and community and len(area_links) == 1 and price and label):
        return None
    identifier = heading["houseid"]
    name = community.get_text(strip=True)
    district = area_links[0].get_text(strip=True)
    if not district or district != areas[area_links[0]["href"]]:
        return None
    if not re.fullmatch(r"\d{1,10}", identifier) or not name or re.search(r"\d{7}|电话|微信|联系", name):
        return None
    fields = [span.get_text(strip=True) for span in terms.select("span")]
    if len(fields) < 2:
        return None
    rooms = re.fullmatch(r"([1-9]\d*)室(?:\d+厅)?(?:\d+卫)?", fields[0])
    size = re.fullmatch(r"建筑面积\s*(\d+(?:\.\d+)?)㎡", fields[-1])
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)\s*元/月", price.get_text("", strip=True))
    mode = re.match(r"^(整租|合租)(?:\s*[|｜]|$)", label.get_text("", strip=True))
    if not (rooms and size and rent and mode):
        return None
    return {
        "source_listing_id": identifier,
        "community_name": name,
        "district": district if district.endswith(("区", "市", "县", "镇")) else district + "区",
        "rental_type": "entire" if mode[1] == "整租" else "shared",
        "layout": rooms[1] + "br",
        "area_sqm": float(size[1]),
        "monthly_rent": float(rent[1]),
        "listing_status": "active",
        "product": "unknown",
    }


def parse_leyoujia(html, *, city, district, rooms, page):
    """The first city page mixes districts and layouts. Filter on actual values downstream."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("li.item.clearfix")
    if not cards:
        return []
    current = soup.select_one(".pages-tits")
    city_links = soup.find_all("a", href=f"https://{city}.leyoujia.com")
    if not current or current.get_text(strip=True) not in {a.get_text(strip=True) for a in city_links}:
        raise ValueError("LEYOUJIA_CITY_MISMATCH")
    pagination = soup.select_one(".jjs-new-page .current")
    if page != 1 or not pagination or pagination.get_text(strip=True) != "1":
        raise ValueError("LEYOUJIA_PAGE_MISMATCH")
    areas = {
        a["href"]: a.get_text(strip=True)
        for a in soup.select(".area-sup a[href]")
        if re.fullmatch(r"/zf/a\d+/", a["href"])
    }
    return [_leyoujia_card(card, areas) for card in cards]
