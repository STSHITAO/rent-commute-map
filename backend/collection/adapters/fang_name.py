"""First Shanghai whole-rental page only. Never follow listings or suggested homes."""

import re
from datetime import date
from urllib.parse import quote, urlsplit

import requests
from bs4 import BeautifulSoup

from backend.app.config.source_registry import SourceRegistry
from backend.collection.adapters import fang
from backend.collection.targeting import name_key, public_name


SOURCE_ID = "fang"
CITY = "shanghai"
AREAS = {
    "徐汇区": "a019",
    "长宁区": "a020",
    "静安区": "a021",
    "黄浦区": "a024",
    "虹口区": "a023",
    "杨浦区": "a026",
    "普陀区": "a028",
    "浦东新区": "a025",
    "闵行区": "a018",
    "宝山区": "a030",
    "嘉定区": "a029",
    "青浦区": "a031",
    "奉贤区": "a032",
    "金山区": "a035",
    "松江区": "a0586",
    "崇明区": "a0996",
}


def fetch(session, district, name, page=1):
    code = AREAS.get(district)
    if not code or type(page) is not int or page != 1 or not public_name(name):
        raise ValueError("FANG_INVALID_SCOPE")
    record = SourceRegistry.load().require_local(SOURCE_ID, date.today())
    if urlsplit(record.acquisition_url).netloc != "zu.fang.com":
        raise ValueError("FANG_SOURCE_MISMATCH")
    prefix = f"/sh/house-{code}/"
    url = f"https://zu.fang.com{prefix}n31-kw{quote(name.strip(), safe='')}/"
    session.trust_env = False
    try:
        response = session.get(url, timeout=(8, 20), allow_redirects=False)
    except requests.RequestException as exc:
        raise ValueError("FANG_NETWORK_ERROR") from exc
    if response.status_code != 200:
        raise ValueError(f"FANG_HTTP_{response.status_code}")
    html = response.content.decode("utf-8-sig")
    doc = BeautifulSoup(html, "html.parser")
    title = doc.title.get_text(strip=True) if doc.title else ""
    if "上海" not in title or re.search("登录|验证|访问受限|captcha|challenge|blocked", title, re.I):
        raise ValueError("FANG_ACCESS_OR_FORMAT")
    search = doc.select_one("input#input_key")
    target = name_key(name)
    if (
        not search
        or name_key(search.get("value", "")) != target
        or not doc.select_one(f'a.selected.org[href^="{prefix}"]')
        or "整租" not in {x.get_text(strip=True) for x in doc.select("a.org")}
    ):
        raise ValueError("FANG_SCOPE_MISMATCH")
    # An empty query can still display sixty irrelevant recommendations.
    if "没有找到相符的房源" in doc.get_text(strip=True):
        return []
    current = doc.select_one(".pageNow")
    if not current or current.get_text(strip=True) != "1":
        raise ValueError("FANG_PAGE_MISMATCH")
    cards = fang.parse(html, city_code="sh", area_code=code, district=district, all_layouts=True)
    if not cards:
        raise ValueError("FANG_PARSE_FAILED")
    return [c if c and name_key(c["community_name"]) == target else None for c in cards]
