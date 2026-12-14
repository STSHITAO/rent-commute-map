"""Offline fixtures only. Check scope loss, temporal identity, graph ambiguity and leakage."""

import json
import sqlite3
from contextlib import closing

import pytest

from backend.app.config.source_registry import SourceRegistry
from backend.app.services.geo import Coordinates
from backend.collection import client as collector
from backend.collection import entities
from backend.collection import linkage as ml
from backend.collection import snapshot as experiment
from backend.collection.adapters.core import parse_fang

AT = "2026-01-05T01:00:00.000000Z"


def row(key="1", **changes):
    values = dict(
        city="nanjing",
        district="鼓楼区",
        family="fang",
        source_id="fang",
        source_listing_id=key,
        community_id="c1",
        community_name="甲花园",
        name="甲花园",
        layout="1br",
        area_sqm=55.0,
        monthly_rent=2000.0,
        listing_status="active",
        observed_at=AT,
        product="residential",
        rental_type="entire",
        coord_confidence="single",
        coordinate_source="osm",
        lat=32.1,
        lng=118.78,
        coord_type="wgs84",
        rule="exact",
        price_type="listing",
        review=[],
    )
    return dict(values, **changes)


def test_normalization_scope_extremes_and_privacy():
    plan = collector.load_plan()
    valid = collector.clean(
        row(
            district="南京市鼓楼",
            city="南京市",
            layout="一室一厅",
            monthly_rent="2.4万元/年",
            area_sqm="40㎡",
            phone="hidden",
        ),
        plan,
        "fang",
        AT,
    )
    assert valid["area_sqm"] == 40 and valid["monthly_rent"] == 2000
    assert "phone" not in valid and valid["layout"] == "1br"
    assert collector.measure("1,000平方英尺", "area") == 92.903
    ended = collector.clean(row(listing_status="inactive", monthly_rent=None), plan, "fang", AT)
    assert ended["monthly_rent"] is None and not ml.latest([ended])
    for amount in ["面议", "-1", "100元/日", "1.5万起", None]:
        with pytest.raises(ValueError):
            collector.clean(row(monthly_rent=amount), plan, "fang", AT)
    for changes in (
        {"district": "玄武区"},
        {"community_name": "联系经纪人"},
        {"area_sqm": 0},
        {"source_listing_id": "13611112222"},
        {"city": "上海"},
    ):
        with pytest.raises(ValueError):
            collector.clean(row(**changes), plan, "fang", AT)
    assert collector.clean(row(monthly_rent=60000), plan, "fang", AT)["review"]
    for mode, product in (
        ("shared", "residential"),
        ("unknown", "residential"),
        ("entire", "office"),
        ("entire", "managed"),
        ("entire", "commercial_apartment"),
        ("entire", "unknown"),
    ):
        assert not experiment.in_scope(row(rental_type=mode, product=product))


def test_fang_city_and_district_are_parameters():
    html = """<dl class="list"><dd class="info rel">
        <p class="title"><a href="/sh/chuzu/1_123_1.htm"></a></p>
        <p class="font15">整租|1室|32㎡</p><div class="moreInfo"><span class="price">3000</span>元/月</div>
        <p class="gray6 mt12"><a href="/sh/house-a025/">浦东</a><a href="/sh/house-xm123/">甲花园</a></p>
        </dd></dl>"""
    kw = dict(city="shanghai", district="浦东新区", city_code="sh", rooms=1, page=1)
    assert parse_fang(html, area_code="a025", **kw)[0]["district"] == "浦东新区"
    assert parse_fang(html, area_code="a0265", **kw) == [None]
    assert parse_fang(html, area_code="a02", **kw) == [None]
    assert parse_fang(html.replace("a025/", "a025-b501/"), area_code="a025", **kw)[0]["layout"] == "1br"


def test_latest_and_multilevel_candidates_do_not_confirm_physical_identity():
    new = row(monthly_rent=2400, observed_at="2026-01-05T10:00:00Z")
    assert ml.latest([new, row()]) == [new]
    assert ml.latest([row(), dict(new, listing_status="inactive")]) == []
    with pytest.raises(ValueError):
        ml.latest([row(), row(monthly_rent=3000)])
    rows = [
        row(),
        row("2"),
        row("3", family="beike", source_id="ke"),
        row("4", family="beike", source_id="lianjia"),
    ]
    edges = ml.link(rows)
    assert len(edges) == 6 and {p["level"] for p in edges} == {"L2", "L3", "L4"}
    assert {p["status"] for p in edges} == {"high"}
    assert len(ml.condense(rows, edges, "id")) == 4
    assert len(ml.condense(rows, edges, "high")) == 1
    assert not ml.link([row(), row("2", layout="2br"), row("3", community_id="other")])
    assert SourceRegistry.load()["anjuke"].family == "group58"
    assert SourceRegistry.load()["meethome"].family == "i5i5j"


def test_do_not_collapse_transitive_neighbors_or_fit_on_holdouts():
    rows = [row(str(i), monthly_rent=2000 + 200 * i) for i in range(3)]
    edges = ml.link(rows)
    assert len(edges) == 2
    assert len(ml.condense(rows, edges, "broad")) == 2
    assert len(ml.condense(rows, edges, "high")) == 3
    gov = row("10", source_id="njzl", family="njzl", monthly_rent=4000, split="external")
    duplicate = dict(gov, source_listing_id="20", monthly_rent=2000)
    assert ml.split(gov, set(), "njzl") == "external"
    assert ml.split(gov, {ml.identity(gov)}, "njzl") == "train"
    training = [row(), dict(gov, source_listing_id="old", monthly_rent=9000)]
    metrics, checks = ml.validate(training, [gov, duplicate], ml.link(training + [gov, duplicate]), "njzl")
    assert metrics["external"]["duplicate_risk"] == 1
    assert checks[0]["median"] == 2000 and metrics["external"]["matched"]["median"]["mdape"] == 0.5
    assert metrics["external"]["six"]["n"] == 0
    stats = ml.distribution([row("1"), row("2"), gov])
    assert stats["median"] == 2000 and stats["family_median"] == 3000


def test_district_identity_phase_conflict_and_independent_votes():
    def point(source, lat):
        return dict(
            community_id=source,
            source=source,
            name="甲花园一期",
            point=Coordinates(lat=lat, lng=118.77),
            source_url="https://example.org",
            license="test",
            lat=lat,
            lng=118.77,
            coord_type="wgs84",
        )

    plan = {"city": "nanjing", "district": "鼓楼区"}
    points = [point("osm", 32.1), point("second", 32.115)]
    assert entities.resolve(["甲花园一期"], plan, points, {})[0]["甲花园一期"]["rule"] == "conflict"
    assert entities.blind_osm(["甲花园一期"], plan, points, 200)["within"] == 0
    points.append(point("third", 32.1001))
    names = ["甲花园一期", "甲花园1期", "甲花园二期", "甲花园北区"]
    resolved, _, _, review = entities.resolve(names, plan, points, {})
    assert resolved[names[0]]["community_id"] == resolved[names[1]]["community_id"]
    assert review[names[0]]["supported"] == ["osm", "third"]
    assert resolved[names[2]]["lat"] is None and resolved[names[3]]["lat"] is None
    assert entities.stable("a", "区", "甲") != entities.stable("b", "区", "甲")


def test_snapshot_replay_includes_unknown_and_unmatched_without_leakage(tmp_path, monkeypatch):
    plan = collector.load_plan()
    for key in ("baseline", "aliases", "additional_aliases"):
        plan.pop(key, None)
    plan.update(catalogs=[], inputs=["pages"])
    monkeypatch.setattr(experiment, "BASE", tmp_path)
    pages = tmp_path / "pages"
    pages.mkdir()
    for i in range(2):
        at = AT.replace("01:00", f"0{i + 1}:00")
        records = [row(observed_at=at), row("2", rental_type="unknown", observed_at=at)]
        (pages / f"{i}.json").write_text(
            json.dumps(
                dict(
                    rows=records,
                    observed_at=at,
                    source="fang",
                    url="https://zu.fang.com/nj/",
                    seconds=0.1,
                    metrics=dict(accepted=2, cards=3, incomplete=1),
                )
            ),
            encoding="utf8",
        )
    out = tmp_path / "result"
    for _ in range(2):
        report = experiment.build(plan, [], out)
        assert report["observations"] == 4 and report["active"] == 2 and report["raw"]["replayed"] == 2
        assert report["all_geo"]["matched"] == 0 and sum(report["split"].values()) == 1
    with closing(sqlite3.connect(out / "research.db")) as db:
        assert db.execute("select count(*) from repeat_observations").fetchone()[0] == 2
        assert db.execute("select sum(count) from quarantine").fetchone()[0] == 2
