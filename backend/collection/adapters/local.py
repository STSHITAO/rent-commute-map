"""Local list-only rental adapters. Do not request links found on a card."""

import re

from bs4 import BeautifulSoup


def _house365_card(card, district):
    heading = card.select_one(".z-list-item-title a[house-id]")
    terms = card.select_one(".z-list-type-box")
    address = card.select_one(".z-list-address > span:not(.subway_tips)")
    price = card.select_one(".z-list-price")
    if not all((heading, terms, address, price)):
        return None
    # Use only the structured rental-mode prefix. The rest is listing copy.
    mode = re.match(r"^(整租|合租)\s*·", heading.get_text(strip=True)[:8])
    listing = heading.get("house-id", "")
    fields = terms.get_text("", strip=True).split("|")
    if not mode or not re.fullmatch(r"[0-9]{1,10}", listing) or len(fields) < 2:
        return None
    layout = re.fullmatch(r"([1-9]\d*)\s*室(?:\s*\d+\s*厅)?", fields[0])
    area = re.fullmatch(r"(\d+(?:\.\d+)?)\s*㎡", fields[1])
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)\s*元/月", price.get_text("", strip=True))
    community = address.get_text(strip=True)
    if not (layout and area and rent and community) or re.search(r"\d{7}|电话|微信|联系", community):
        return None
    return {
        "source_listing_id": listing,
        "community_name": community,
        "district": district,
        "rental_type": "entire" if mode[1] == "整租" else "shared",
        "layout": layout[1] + "br",
        "area_sqm": float(area[1]),
        "monthly_rent": float(rent[1]),
        "listing_status": "active",
        "product": "residential",
    }


def parse_house365(html, *, city, district, rooms, page, shared=False):
    """Validate the selected district, residential type, rental mode, bedroom and page."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".z-list-item")
    if not cards:
        return []
    active = {a.get_text(strip=True) for a in soup.select("a.z-filter-this")}
    bedroom = soup.select_one(".hux_val")
    pagination = soup.select_one(".pagination__item.on")
    if not {district, "住宅", "合租" if shared else "整租"} <= active:
        raise ValueError("HOUSE365_SCOPE_MISMATCH")
    if rooms is not None and (
        not bedroom or bedroom.get_text(strip=True) != {1: "一室", 2: "二室"}.get(rooms)
    ):
        raise ValueError("HOUSE365_ROOMS_MISMATCH")
    if (pagination.get_text(strip=True) if pagination else "1") != str(page):
        raise ValueError("HOUSE365_PAGE_MISMATCH")
    return [_house365_card(card, district) for card in cards]


def _haofang_card(card, district, product):
    identifier = card.get("data-id", "")
    fields = [span.get_text(strip=True) for span in card.select(".type-top .house-span")]
    price = card.select_one(".price-div .price")
    if not (re.fullmatch(r"\d{1,10}", identifier) and 3 <= len(fields) <= 4 and price):
        return None
    layout = re.fullmatch(r"([1-9]\d*)室(?:\d+厅)?", fields[0])
    area = re.fullmatch(r"(\d+(?:\.\d+)?)㎡", fields[1])
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)元/月", price.get_text("", strip=True))
    # The direction can be absent. Never mistake a direction for a missing community.
    community = fields[-1]
    if not (layout and area and rent and community) or re.fullmatch(
        r"(?:朝?[东西南北]+|暂无|未知|--)", community
    ):
        return None
    if re.search(r"\d{7}|电话|微信|联系", community):
        return None
    return {
        "source_listing_id": identifier,
        "community_name": community,
        "district": district,
        "rental_type": "unknown",
        "layout": layout[1] + "br",
        "area_sqm": float(area[1]),
        "monthly_rent": float(rent[1]),
        "listing_status": "active",
        "product": product,
    }


def parse_haofang(html, *, city, district, rooms, page):
    """Youjuke mobile list. Neither product type nor number of rooms proves whole-unit tenancy."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".house-list.personal-list")
    if not cards:
        return []
    current = soup.select_one(".regol a.select[href]")
    if not current or current.get_text(strip=True) != district:
        raise ValueError("HAOFANG_SCOPE_MISMATCH")
    if page != 1 or any(card.get("data-page") != "0" for card in cards):
        raise ValueError("HAOFANG_PAGE_MISMATCH")
    tokens = current["href"].split("/")[-1].removesuffix(".html").split("-")
    if rooms is not None and f"e{rooms}" not in tokens:
        raise ValueError("HAOFANG_ROOMS_MISMATCH")
    kind = soup.select_one('.morebox_li_contain.type [data-value="d1"]')
    residential = "d1" in tokens and kind and kind.get_text(strip=True) == "住宅"
    return [_haofang_card(card, district, "residential" if residential else "unknown") for card in cards]


def _njshjf_card(card):
    listing = card.select_one('.txt .tit a[href*="chuzhudetail_"]')
    address = card.select_one(".address")
    community = card.select_one(".address .add-g")
    info = card.select(".info > span")
    price = card.select_one(".price p")
    if not (listing and community and address and len(info) >= 2 and price):
        return None
    key = re.fullmatch(r"(?:/house/)?chuzhudetail_(\d{1,10})", listing["href"])
    # The selected list covers the entire city. A brokerage label can mention
    # Gulou even for a property in another district. Only read the address field.
    area_text = "".join(address.find_all(string=True, recursive=False)).strip()
    region = re.match(r"^([\u4e00-\u9fff]{1,8}区)\s*[-－]", area_text)
    name = community.get_text(strip=True)
    if not (key and region and name) or re.search(r"\d{7}|电话|微信|联系", name):
        return None
    rooms = re.fullmatch(r"([1-9]\d*)室(?:\d+厅)?", info[0].get_text(strip=True))
    size = re.fullmatch(r"(\d+(?:\.\d+)?)㎡", info[1].get_text(strip=True))
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)元/月", price.get_text(strip=True))
    if not (rooms and size and rent):
        return None
    return {
        "source_listing_id": key[1],
        "community_name": name,
        "district": region[1],
        "rental_type": "unknown",
        "layout": rooms[1] + "br",
        "area_sqm": float(size[1]),
        "monthly_rent": float(rent[1]),
        "listing_status": "active",
        "product": "unknown",
    }


def parse_njshjf(html, *, city, district, rooms, page):
    """City-wide Nanjing search. Retain each observed district for downstream filtering."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".ul-houseinfo li.item > .con")
    if not cards:
        return []
    current = soup.select_one(".pageNavigation .current")
    if (current.get_text(strip=True) if current else "1") != str(page):
        raise ValueError("NJSHJF_PAGE_MISMATCH")
    return [_njshjf_card(card) for card in cards]
