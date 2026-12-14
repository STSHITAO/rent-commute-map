"""Operator-only municipal lists."""

from bs4 import BeautifulSoup

from backend.collection.adapters import municipal


def parse_operators(html, h, page, district_index):
    doc = BeautifulSoup(html, "html.parser")
    selected = doc.select_one('[data-fname="fr"] .btn-active-filter.active[data-index="3"]')
    if not selected or selected.get_text(strip=True) != "租赁企业":
        raise ValueError("Wrong issuer filter")
    if not doc.select(".lh1.cl.li"):
        if all(
            doc.select_one(f'[data-fname="{k}"] .btn-active-filter.active[data-index="{v}"]')
            for k, v in (("d", district_index), ("h", h), ("r", 1), ("ru", 1))
        ):
            return []
        raise ValueError("Wrong district or layout")
    cards = municipal.municipal_parse(html, h, page, district_index, issuers=True)
    for card, node in zip(cards, doc.select(".lh1.cl.li")):
        if card and not card["issuer"]:
            for span in node.select(".li_info .mb15 span"):
                legal = municipal.organization(span.get_text(strip=True))
                if legal:
                    card["issuer"] = legal
                    break
    return cards
