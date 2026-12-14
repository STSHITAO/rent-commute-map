"""Offline regression checks for the municipal issuer and market comparisons."""

from datetime import date

import pytest
from bs4 import BeautifulSoup

from backend.collection.adapters.municipal import municipal_issuer, organization
from backend.collection.client import load_plan
from backend.collection.linkage import identity
from backend.collection.validation import issuers as study
from backend.collection.validation import market


def test_only_legal_entity_retained():
    def issuer(label):
        return municipal_issuer(
            BeautifulSoup(
                '<div class="li_info"><div class="mb15">ID：151<span>** ｜ ' + label + "</span></div></div>",
                "html.parser",
            )
        )

    assert issuer("南京样本经纪有限公司") == "南京样本经纪有限公司"
    for name in ("***", "个人", "测试电话12345678901公司", "南京甲公司|个人", "经纪人"):
        assert issuer(name) is None
    assert organization(None) is None


@pytest.mark.parametrize("source", ["wuba", "anjuke"])
def test_rank_pages_are_not_offers_and_duplicate_ranks_are_collapsed(source):
    parts = []
    for room in range(1, 3):
        for kind in ("最高", "最低", "上涨最多", "下跌最多"):
            parts += ["鼓楼租金" + kind + "的小区", "甲花园", str(room * 1500), "元/月", "2%"]
    markup = (
        "<div><ul>"
        + "".join("<li>" + t + "</li>" for t in ["一室", "二室", "三室", "四室", "四室以上"])
        + "</ul>"
    )
    tag = "div" if source == "wuba" else "li"
    cls = "rank-item" if source == "wuba" else "price-most-mod"
    doc = BeautifulSoup(
        markup + f'<{tag} class="{cls}">' + " ".join(parts) + f"</{tag}></div>", "html.parser"
    )
    tokens = market.sections(doc, source, "鼓楼")
    report = market.rank_rows(tokens, "鼓楼")
    assert len(report) == 8 and report[4] == [2, "high", "甲花园", 3000]
    plan = load_plan()
    raw = dict(
        source_id=source,
        city=plan["city"],
        district=plan["district"],
        area="鼓楼",
        rows=report,
        read_date="2026-12-14",
        url=plan["market_reports"][source],
    )
    result = study.market_rows([raw], plan)
    assert len(result) == 2 and all(x["rank_entries"] == 4 and "source_listing_id" not in x for x in result)
    raw["rows"][1][3] = 3120
    assert study.market_rows([raw], plan)[0]["amount"] is None
    with pytest.raises(ValueError):
        study.market_rows([dict(raw, city="another")], plan)
    with pytest.raises(ValueError):
        market.inspect_url(source, "https://nj.zf.58.com/zujin/gulouqu/ershi/", date.today())
    with pytest.raises(ValueError):
        market.rank_rows(tokens, "江宁")


def test_intra_family_is_one_vote_and_phases_stay_separate():
    p = load_plan()
    reports = [
        dict(
            city=p["city"],
            district=p["district"],
            source_id=s,
            area="鼓楼",
            url=url,
            read_date="2026-12-14",
            rows=[[1, "high", "甲花园(一期)", i], [1, "low", "甲花园二期", 1600]],
        )
        for s, url, i in [
            ("anjuke", p["market_reports"]["anjuke"], 2500),
            ("wuba", p["market_reports"]["wuba"], 3500),
        ]
    ]
    alias = dict(community_id="a", name="甲花园一期", label="甲花园一期", rule="exact")
    local = dict(alias, layout="1br", coordinate_source="osm", coord_confidence="single", n=6, median=3600)
    out, trace, pairs = study.market_check(reports, p, [local], [local], [alias])
    assert len(pairs) == 1 and pairs[0]["reference"] == 3000
    assert out["same_family"]["six"]["median_signed"] == 600
    assert out["same_family"]["six"]["mdape_pct"] == 20
    assert all(t["reason"] == "not_in_base" for t in trace if "二期" in t["label"])
    assert study.market_key("甲花园北区", "鼓楼区") != study.market_key("甲花园南区", "鼓楼区")


def test_frozen_comparison_removes_source_and_possible_overlap():
    def item(key, src="njzl", split="train", rent=2000, risk="none"):
        return dict(
            community_id="a",
            city="nanjing",
            name="甲花园",
            layout="1br",
            family=src,
            source_id=src,
            source_listing_id=key,
            issuer=None,
            split=split,
            monthly_rent=rent,
            coord_confidence="single",
            product="residential",
            rule="exact",
            rental_type="entire",
            duplicate_evidence=risk,
            lat=32.0,
            lng=118.0,
            coord_type="wgs84",
            area_sqm=50.0,
            observed_at="2026-12-12T00:00:00Z",
            coordinate_source="osm",
            district="鼓楼区",
        )

    old = [item("a", rent=4500), item("b", "fang", rent=3100), item("c", "fang", split="mixed", rent=5000)]
    current = [old[0], item("d", risk="uncertain"), item("e")]
    results, checks = study.agency_check(old, current, "njzl")
    assert results["train"] == 1 and results["sources"] == ["fang"]
    assert results["fresh"]["all"]["n"] == 2 and results["fresh_screened"]["all"]["n"] == 1
    assert results["fresh_screened"]["all"]["median_signed"] == 1100
    assert checks[-1]["listing_key"] == identity(current[-1])


def test_enterprise_inventory_requires_an_active_verified_filter():
    from backend.collection.adapters.operators import parse_operators

    selectors = "".join(
        f'<div data-fname="{k}"><a class="btn-active-filter active" data-index="{v}">租赁企业</a></div>'
        for k, v in {"fr": 3, "r": 1, "d": 4, "h": 1, "ru": 1}.items()
    )
    assert parse_operators(selectors, 1, 1, 4) == []
    with pytest.raises(ValueError):
        parse_operators(selectors.replace("租赁企业", "个人"), 1, 1, 4)
    with pytest.raises(ValueError):
        parse_operators(selectors, 2, 1, 4)
