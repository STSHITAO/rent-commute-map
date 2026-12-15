"""One public Nanjing residential whole-unit list, restricted to an exact community."""

import re
from datetime import date
from functools import lru_cache
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from backend.app.config.source_registry import SourceRegistry
from backend.app.db.raw_store import ROOT, normalize_name
from backend.collection.adapters.local import parse_house365
from backend.collection.client import load_plan


@lru_cache(maxsize=1)
def _plan():
    return load_plan(ROOT / "config/collection/nanjing_city.yaml")


def _url(district, name, page):
    plan = _plan()
    area = plan["districts"].get(district, {}).get("house365")
    if not area or type(page) is not int or page < 1:
        raise ValueError("HOUSE365_INVALID_SCOPE")
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[一-鿿A-Za-z0-9 （）()·]{2,48}", name)
        or not re.search(r"[一-鿿]", name)
        or re.search(r"\d{7}|电话|微信|联系|单元|\d室|\d栋|\d号楼", normalize_name(name))
    ):
        raise ValueError("HOUSE365_INVALID_NAME")
    source = SourceRegistry.load().require_local("house365", date.today())
    template = plan["sources"]["house365"]["first" if page == 1 else "next"]
    base = template.replace("-h{rooms}", "").format(area=area, page=page)
    if not base.startswith(source.acquisition_url) or not base.endswith(".html"):
        raise ValueError("HOUSE365_INVALID_SOURCE")
    return f"{base[:-5]}-kw{quote(name.strip(), safe='')}.html"


def fetch(session, district, name, page=1):
    """One direct request. The caller schedules requests at least four seconds apart."""
    url = _url(district, name, page)
    session.trust_env = False
    try:
        response = session.get(url, timeout=(8, 20), allow_redirects=False)
    except requests.RequestException as exc:
        raise ValueError("HOUSE365_NETWORK_ERROR") from exc
    if response.status_code != 200:
        raise ValueError(f"HOUSE365_HTTP_{response.status_code}")
    html = response.content.decode("utf-8-sig")
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    if not title or re.search(r"登录|验证|访问受限|captcha|challenge|blocked|forbidden", title, re.I):
        raise ValueError("HOUSE365_ACCESS_OR_FORMAT")
    keyword = soup.select_one("input#do_link_zufang")
    target = normalize_name(name)
    active = {a.get_text(strip=True) for a in soup.select("a.z-filter-this")}
    if (
        not keyword
        or normalize_name(keyword.get("value", "")) != target
        or not {district, "住宅", "整租"} <= active
    ):
        raise ValueError("HOUSE365_SCOPE_MISMATCH")
    rows = parse_house365(html, city="nanjing", district=district, rooms=None, page=page)
    if not rows:
        if "当前没有符合该搜索条件的房源" in soup.get_text(strip=True):
            return []
        raise ValueError("HOUSE365_ACCESS_OR_FORMAT")
    if not any(rows):
        raise ValueError("HOUSE365_PARSE_FAILED")
    return [
        row
        if row and row["rental_type"] == "entire" and normalize_name(row["community_name"]) == target
        else None
        for row in rows
    ]
