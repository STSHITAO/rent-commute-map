"""Local-only searches from the Nanjing municipal public rental list."""

from datetime import date
from functools import lru_cache
from urllib.parse import quote, urljoin

import yaml
from bs4 import BeautifulSoup

from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.db.raw_store import normalize_name
from backend.collection.adapters.municipal import community_label, municipal_card


@lru_cache(maxsize=1)
def _districts():
    plan = DEFAULT_SOURCE_REGISTRY.parent / "collection" / "nanjing_city.yaml"
    return yaml.safe_load(plan.read_text(encoding="utf-8-sig"))["districts"]


def parse(html, district, name, page, index):
    """The site does substring search. Keep only exact names in the requested district."""
    doc = BeautifulSoup(html, "html.parser")
    field = doc.select_one('#searchHouseForm[data-fname="kw"] #keywords')
    if not field or field.get("value") != name:
        raise ValueError("njzl: keyword not confirmed")
    cards = doc.select(".lh1.cl.li")
    filters = {"r": 1, "ru": 1, "d": index, "h": 0}
    # Verified empty pages have no pagination control.
    if cards or doc.select_one('[data-fname="p"]'):
        filters["p"] = page
    for key, value in filters.items():
        selected = doc.select(f'[data-fname="{key}"] .btn-active-filter.active')
        if [node.get("data-index") for node in selected] != [str(value)]:
            raise ValueError("njzl: unconfirmed filter " + key)
    if not cards:
        if "没有找到相关房源，建议您换个搜索条件试试" in doc.stripped_strings:
            return []
        raise ValueError("njzl: unknown empty response")

    rows = []
    target = normalize_name(name)
    for card in cards:
        row = municipal_card(card)
        if (
            row
            and row["district"] == district
            and normalize_name(community_label(row["community_name"])) == target
        ):
            row["community_name"] = name
            rows.append(row)
        else:
            rows.append(None)
    return rows


def fetch(session, district, name, page=1):
    """One public search only. Caller spaces requests and stops on access errors."""
    index = _districts().get(district, {}).get("njzl")
    if not index or type(page) is not int or page < 1:
        raise ValueError("njzl: invalid district or page")
    if not name.strip() or any(c in name for c in "_/\\?#%\r\n"):
        raise ValueError("njzl: invalid search name")
    spec = SourceRegistry.load().require_local("njzl", date.today())
    query = f"kw-{quote(name, safe='')}_r-1_d-{index}_ru-1"
    if page > 1:
        query += f"_p-{page}"
    url = urljoin(spec.acquisition_url, "/rent/houselist/" + query)
    session.trust_env = False
    response = session.get(url, timeout=(8, 20), allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"njzl: HTTP {response.status_code}")
    return parse(response.content.decode("utf-8"), district, name, page, index)
