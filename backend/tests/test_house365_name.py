from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from backend.collection.adapters.house365_name import fetch


def _card(name, mode="整租"):
    return f"""
    <div class="z-list-item">
        <div class="z-list-item-title"><a house-id="13579">{mode}·</a></div>
        <div class="z-list-type-box">3室1厅|81㎡</div>
        <div class="z-list-address"><span>{name}</span></div>
        <div class="z-list-price">3100元/月</div>
    </div>
    """


class _Session:
    def __init__(self, body, status=200, keyword="颂德里小区"):
        self.calls = []
        self.status = status
        self.html = f"""
        <title>南京租房</title>
        <a class="z-filter-this">鼓楼区</a>
        <a class="z-filter-this">住宅</a>
        <a class="z-filter-this">整租</a>
        <input id="do_link_zufang" value="{keyword}"/>
        {body}"""

    def get(self, url, *, timeout, allow_redirects):
        assert not self.trust_env and not allow_redirects and timeout
        self.calls.append(unquote(url))
        return SimpleNamespace(status_code=self.status, content=self.html.encode())


def test_exact_keyword_only():
    session = _Session(_card("颂德里小区") + _card("颂德里小区南区") + _card("颂德里小区", "合租"))
    rows = fetch(session, "鼓楼区", "颂德里小区")
    assert session.calls == ["https://nj.rent.house365.com/district_rent/d1-r1-x1-kw颂德里小区.html"]
    assert rows[0]["monthly_rent"] == 3100 and rows[0]["layout"] == "3br"
    assert rows[1:] == [None, None]
    assert fetch(_Session(_card("颂德里小区二期")), "鼓楼区", "颂德里小区") == [None]
    assert fetch(_Session("<p>当前没有符合该搜索条件的房源</p>"), "鼓楼区", "颂德里小区") == []


@pytest.mark.parametrize(
    ("session", "error"),
    [
        (_Session("", status=302), "HTTP_302"),
        (_Session("", status=429), "HTTP_429"),
        (_Session("请完成验证"), "ACCESS_OR_FORMAT"),
        (_Session(_card("颂德里小区"), keyword="颂德里"), "SCOPE_MISMATCH"),
        (_Session('<div class="z-list-item"></div>'), "PARSE_FAILED"),
    ],
)
def test_fail_closed(session, error):
    with pytest.raises(ValueError, match=error):
        fetch(session, "鼓楼区", "颂德里小区")
    assert len(session.calls) == 1


def test_scope_before_fetch_and_page_check():
    session = _Session(_card("颂德里小区"))
    for district, name in [("其他", "颂德里小区"), ("鼓楼区", "../小区"), ("鼓楼区", "小区13812345678")]:
        with pytest.raises(ValueError, match="INVALID"):
            fetch(session, district, name)
    assert not session.calls
    with pytest.raises(ValueError, match="PAGE_MISMATCH"):
        fetch(session, "鼓楼区", "颂德里小区", page=2)
