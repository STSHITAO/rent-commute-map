"""Municipal list filters, rent units and corporate issuers."""

import re

from bs4 import BeautifulSoup


def community_label(name):
    # Some community fields include a building or apartment number.
    return re.sub(r"(?:[一二三四五六七八九十\d]+(?:幢|栋|单元|楼|室))+$", "", name).strip()


def municipal_card(card, *, shared=False):
    location = card.select_one(".district .location")
    id_node = card.select_one(".li_info .mb15")
    price = card.select_one(".price_num")
    terms = [tag.get_text(strip=True) for tag in card.select(".infos .fs14:not(.line)")[:2]]
    if not (location and id_node and price and len(terms) == 2 and location.find_next_sibling()):
        return None
    # The direct text holds the displayed ID. Skip the nested brokerage span.
    key = re.search(r"ID\s*[：:]\s*(\d+)", "".join(id_node.find_all(string=True, recursive=False)))
    area = re.fullmatch(r"(\d+(?:\.\d+)?)㎡", terms[0])
    rent = re.fullmatch(r"(\d+(?:\.\d+)?)元/月", price.parent.get_text("", strip=True))
    count = terms[1].removesuffix("居室").translate(str.maketrans("一二三四五六七八九", "123456789"))
    layout = count + "br" if re.fullmatch(r"[1-9]\d*", count) else None
    mode = "分租" if shared else "整租"
    if not (
        key
        and area
        and rent
        and layout
        and any(t.get_text(strip=True) == mode for t in card.select(".labels .label"))
    ):
        return None
    return dict(
        source_listing_id=key[1],
        community_name=location.get_text(strip=True),
        district=location.find_next_sibling().get_text(strip=True),
        rental_type="shared" if shared else "entire",
        layout=layout,
        area_sqm=float(area[1]),
        monthly_rent=float(rent[1]),
        listing_status="active",
    )


def organization(value):
    # Only a legal entity name. Never retain the first segment (broker) or free text.
    value = (value or "").strip()
    if re.fullmatch(r"[\u4e00-\u9fff()（）A-Za-z]{3,48}公司", value):
        return value
    return None


def municipal_issuer(node):
    for span in node.select(".li_info .mb15 span"):
        parts = re.split(r"[|｜]", span.get_text(strip=True))
        if len(parts) == 2:
            return organization(parts[1])
    return None


def municipal_parse(html, rooms, number, district_index=4, *, issuers=False, shared=False, neighborhood=None):
    page = BeautifulSoup(html, "html.parser")
    if neighborhood is not None:
        index, label = neighborhood
        element = page.select_one(f'[data-fname="d1"] .btn-active-filter.active[data-index="{int(index)}"]')
        if not element or element.get_text(strip=True) != label:
            raise ValueError("Unexpected active neighborhood")
    for name, value in {
        "r": 2 if shared else 1,
        "d": district_index,
        "ru": 1,
        "h": 0 if shared else (rooms or 0),
        "p": number,
    }.items():
        if not page.select_one(f'[data-fname="{name}"] .btn-active-filter.active[data-index="{value}"]'):
            raise ValueError("Unexpected active filter " + name)
    rows = []
    for node in page.select(".lh1.cl.li"):
        row = municipal_card(node, shared=shared)
        if row and issuers:
            row["issuer"] = municipal_issuer(node)
        rows.append(row)
    return rows
