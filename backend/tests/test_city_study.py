"""Offline safeguards for city-wide sampling, validation and candidate resolution."""

from pathlib import Path

import pytest

from backend.collection import linkage as ml
from backend.collection import plans as cc
from backend.collection import resolution as cr
from backend.collection.catalog import project
from backend.collection.client import load_plan
from backend.collection.validation import area as ce


def record(idx, **changes):
    x = dict(
        city="metro",
        district="中区",
        source_id="s",
        family="s",
        source_listing_id=str(idx),
        observed_at="2026-01-03T10:00:00Z",
        split="train",
        layout="2br",
        community_id="c1",
        name="东苑",
        rental_type="entire",
        monthly_rent=2500,
        area_sqm=60,
        coordinate_source="osm",
        coord_confidence="single",
        lat=32,
        lng=118,
        coord_type="wgs84",
        fresh=1,
    )
    return dict(x, **changes)


def test_config_generates_two_different_district_filter_ids():
    plan = load_plan(Path("config/collection/nanjing_city.yaml"))
    for source, part in [("njzl", "_d-6_"), ("house365", "/d7-")]:
        spec = cc.for_area(plan, source, "栖霞区", 2)["sources"][source]
        assert part in spec["next"] and spec["rooms"] == [2]
    assert cc.for_area(plan, "njzl", "栖霞区", 1)["sources"]["njzl"]["params"]["district_index"] == 6
    assert "{area}" in plan["sources"]["njzl"]["next"]


def test_section_identity_and_zone_collision():
    assert cr.section("甲第十二街区") == cr.section("甲12街区")
    assert cr.section("乙（三期）") == cr.section("乙3期")
    assert cr.section("甲第十一街区北区") != cr.section("甲第一街区北区")
    assert cr.section("乙1期南区") != cr.section("乙1期北区")
    plan = {"city": "metro"}
    a = record(1, rule="exact")
    b = record(2, rule="exact", district="西区")
    assert cr.choose_zone([a, b], "东苑", plan, "新区")["lat"] is None
    assert cr.choose_zone([a, dict(b, rule="no_candidate")], "东苑", plan, "新区") == a
    assert not cr.choose_zone([dict(a, coord_confidence="tentative")], "东苑", plan, "新区")["lat"]


def test_marker_projection_excludes_details_and_bad_points():
    hit = dict(newcode=12, projname="甲花园", x=118.8, y=32.1, district="某区", contact="hidden")
    response = {
        "code": 200,
        "data": {"zflist": {"loupanList": {"hit": [hit, dict(hit, x=190), dict(hit, projname="联系我")]}}},
    }
    count, data = project(response)
    assert count == 3 and data == [
        dict(source_id="12", name="甲花园", lat=32.1, lng=118.8, raw_district="某区")
    ]
    with pytest.raises(ValueError):
        project({"code": 403})


def test_screen_keeps_disjoint_area_and_is_price_blind():
    train = [record(0)]
    tests = [
        record(i, source_id="hold", family="hold", split="external", area_sqm=a)
        for i, a in enumerate([60, 63, 64, 65, 90], 1)
    ]

    def screens(rows):
        return [(r["source_listing_id"], s) for r, s in ce.eligible_for_test(rows, train)]

    assert screens(tests) == screens([dict(r, monthly_rent=8000) for r in reversed(tests)])
    assert [s for _, s in screens(tests)].count("train_area_overlap") == 2
    assert [s for _, s in screens(tests)].count("test_area_overlap") == 1
    with pytest.raises(ValueError, match="leakage"):
        ce.evaluate_holdout(train + [dict(tests[0], fresh=0)], "hold")
    with pytest.raises(ValueError, match="Non-training"):
        ce.Estimator(tests)


def test_estimator_excludes_other_districts_phases_and_target_prices():
    train = [record(0, monthly_rent=12000, area_sqm=120)]
    train += [record(i, community_id="c" + str(i), lat=32 + i * 0.001) for i in range(2, 6)]
    train += [record(9, community_id="other", district="西区", lat=32.002, monthly_rent=9000)]
    model = ce.Estimator(train)
    probe = record(10, source_id="hold", family="hold", split="external", area_sqm=40)
    pred = ce.evaluate(model, [probe], train, dict(sized=2, typical=2))[0]
    assert pred["nearby_n"] == 4 and pred["anchor"] == 2500 and pred["n"] == 1
    assert pred["sized"] < pred["typical"] < pred["baseline"]
    assert pred["adjusted"] == pytest.approx(12000 * 2 ** (-0.5))
    assert ce.evaluate(model, [dict(probe, monthly_rent=9999)], train, dict(sized=2, typical=2))[0] == dict(
        pred, actual=9999
    )
    unknown = ce.evaluate(model, [dict(probe, community_id="new")], train, dict(sized=2, typical=2))[0]
    assert unknown["anchor"] and unknown["sized"] is None and unknown["typical"] is None


def test_no_weight_can_be_learned_from_singletons_or_unrelated_cells():
    train = [record(i, community_id=str(i)) for i in range(4)]
    model = ce.Estimator(train)
    assert ce.tune(train)[0] == dict(sized=0, typical=0)
    assert model.params["2br"] == {"cells": 0, "slope": 0.5}
    assert ce.estimate(model.evidence(train[1]), dict(sized=2, typical=2))["typical"] == 2500


def test_dedup_applies_only_to_training_prices_and_is_nontransitive():
    rows = [record(i, area_sqm=60 + 0.4 * i) for i in range(3)]
    model = ce.Estimator(rows)
    assert sorted(p["status"] for p in model.pairs) == ["high", "high", "uncertain"]
    assert len(model.robust) == 2
    assert len(ml.condense(rows, model.pairs, "id")) == 3
    assert ce.metrics([], "sized") is None
    assert ce.metrics([{"sized": 2400, "actual": 2000}], "sized")["within20"] == 100


def test_fallback_large_park_requires_independent_sources_and_disjoint_cluster():
    from backend.app.services.geo import Point

    def p(source, north, num):
        return dict(point=Point(lat=north, lng=118.8), source=source, community_id=str(num))

    pool = [p("osm", 32, 1), p("osm", 32.0003, 2), p("legacy", 32.0001, 3), p("new", 32.0002, 4)]
    assert len(cr.consensus(pool, 200)) == 4
    assert not cr.consensus(pool[:2], 200)
    assert not cr.consensus(pool + [p("other", 32.01, 5)], 200)
    assert not cr.consensus([p("osm", 32, 1), p("legacy", 32.001, 2), p("new", 32.002, 3)], 200)


def test_missing_local_cells_have_no_local_quote_and_region_baseline_is_independent():
    rows = [record(i, community_id="g" + str(i), lat=32 + i * 0.001) for i in range(1, 6)]
    probe = record("probe", community_id="unseen", source_id="hold", family="hold", split="external")
    score = ce.report_checks(ce.evaluate(ce.Estimator(rows), [probe], rows, dict(typical=1, sized=1)))
    assert score["matched"] == 0 and score["no_cell"] == 1
    assert score["near_only"]["district_median"]["n"] == 1 and score["no_estimate"] == 0
