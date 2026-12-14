"""Disposable fixtures, explicitly unrelated to live sampling."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
import yaml

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRegistry
from backend.app.db.quality_gate import ListingMatches
from backend.app.db.raw_store import ROOT, RawObservationStore
from backend.app.db.rent_aggregation import prepare_unit
from backend.app.db.rent_contract import parse_instant
from backend.scripts import pilot_collection as pilot
from backend.tests.wp1_fixtures import CITY, NOW, catalog, plan
from backend.tests.wp3_fixtures import minimal_topology, network_from_data


def campaign(**changes):
    return pilot.Pilot.model_validate(
        {
            "city": CITY,
            "source_id": "source_a",
            "campaign_id": "pilot-q4",
            "adapter": "partner_rows",
            "district": "一区",
            "slice_id": "first",
            "layouts": ["1br", "2br"],
            "rental_type": "entire",
            "price_type": "listing",
            "window_from": "2026-12-01",
            "window_to": "2026-12-07",
            **changes,
        }
    )


def row(id_="one", **changes):
    return dict(
        {
            "source_listing_id": id_,
            "community_name": "甲一期",
            "district": "一区",
            "layout": "2br",
            "rental_type": "entire",
            "price_type": "listing",
            "area_sqm": 50,
            "monthly_rent": 3500,
            "listing_status": "active",
        },
        **changes,
    )


def envelope(spec, **changes):
    return pilot.Page.model_validate(
        {
            "city": spec.city,
            "source_id": spec.source_id,
            "campaign_id": spec.campaign_id,
            "round_no": 1,
            "slice_id": spec.slice_id,
            "page_no": 1,
            "observed_at": f"{spec.window_from}T09:00:00+08:00",
            "evidence_id": "fixture",
            "declared_count": 1,
            "declared_pages": 1,
            "http_status": 200,
            "rows": [row()],
            **changes,
        }
    )


def submit(path, spec, store, *, now=None, resume=False, **changes):
    page = envelope(spec, **changes)
    return pilot.ingest(
        path, spec, page, store.cities, store.sources, now=now or page.observed_at, resume=resume
    )


def test_registered_public_list_pilot_is_local_only(tmp_path):
    proposal = pilot.Pilot.model_validate(
        yaml.safe_load((ROOT / "config" / "collection" / "nanjing.yaml").read_text(encoding="utf-8"))
    )
    assert proposal.district == "鼓楼区" and proposal.layouts == ["1br", "2br"]
    cities, sources = CityConfigRegistry.load(), SourceRegistry.load()
    proposal.authorize(cities, sources, NOW)
    for source_id in ("njzl", "lianjia", "i5i5j", "fang", "anjuke"):
        assert sources.require_local(source_id, NOW.date()).approval_status == "pending"
        for purpose in ("production_aggregation", "validation"):
            with pytest.raises(ValueError, match="SOURCE_NOT_APPROVED"):
                sources.require(source_id, purpose, NOW.date())
    path = tmp_path / "pilot.db"
    for source_id in ("partner_template", "benchmark_seed", "not_registered"):
        spec = proposal.model_copy(update={"source_id": source_id, "adapter": "partner_rows"})
        page = envelope(spec)
        with pytest.raises(ValueError, match="SOURCE_NOT_APPROVED"):
            pilot.ingest(path, spec, page, cities, sources, now=page.observed_at)
        assert not path.exists()
    spec = proposal.model_copy(update={"source_id": "njzl", "adapter": "partner_rows"})
    page = envelope(spec, rows=[row(district=spec.district)])
    pilot.ingest(path, spec, page, cities, sources, now=page.observed_at)
    store = RawObservationStore(tmp_path / "raw.db", cities, sources)
    (first,) = pilot.bridge(path, spec, store, now=page.observed_at)
    assert first["status"] == "partial" and first["unmatched"] == 1
    (again,) = pilot.bridge(path, spec, store, now=page.observed_at)
    assert again["replayed"]


def test_scope_losses_outliers_and_privacy(tmp_path, raw_store):
    path = tmp_path / "pilot.db"
    spec = campaign()
    rows = [
        row(),
        row(),
        row("other", district="二区"),
        row(rental_type="shared"),
        row(layout="3br"),
        row(price_type="transaction"),
        row(monthly_rent=None),
        row("zero", area_sqm=0),
        row("high", monthly_rent=99999),
        row("tiny", area_sqm=400, monthly_rent=1400),
        row(contact="sensitive"),
        row(community_name="联系13812345678"),
        row("x", layout="1br"),
    ]
    result = submit(path, spec, raw_store, rows=rows, declared_count=len(rows))
    assert result["metrics"] == dict(
        cards=13,
        structure_errors=0,
        field_errors=3,
        filtered=4,
        anomalies=3,
        duplicates=1,
        valid=2,
        acquisition_ms=None,
    )
    assert not pilot.report(path, spec)["rounds"][0]["reconciled"]
    assert b"sensitive" not in path.read_bytes() and b"13812345678" not in path.read_bytes()
    with closing(sqlite3.connect(path)) as db:
        assert len(json.loads(db.execute("SELECT quarantine FROM pages").fetchone()[0])) == 3


def test_lianjia_parser_distinguishes_page_failure_field_loss_and_empty():
    spec = campaign(adapter="lianjia_html", source_id="lianjia")

    def parse(html, count=1):
        return pilot.parse_page(spec, envelope(spec, rows=None, html=html, declared_count=count))

    card = """<div class="content__list--item" data-house_code="X1">
        <p class="content__list--item--title"><a>整租·无关内容</a></p>
        <p class="content__list--item--des"><a>一区</a><a>板块</a><a>甲一期</a>/50㎡/2室</p>
        <span class="content__list--item-price"><em>3,500</em> 元/月</span></div>"""
    assert parse("<title>登录</title>")[0] == "ACCESS_RESTRICTED"
    assert parse("<main/>")[1]["structure_errors"] == 1
    assert parse(card.replace("整租", ""))[0] == "ALL_FIELDS_FAILED"
    assert parse(card.replace("整租", "合租"))[1]["filtered"] == 1
    assert parse(card.replace("整租", "已下架 整租"))[2][0]["listing_status"] == "inactive"
    assert parse('<div class="noresult"></div>', 0)[0] is None
    reason, counts, rows, _ = parse(card)
    assert reason is None and counts["valid"] == 1 and "无关内容" not in str(rows)
    assert rows[0]["monthly_rent"] == 3500 and rows[0]["rental_type"] == "entire"


def test_transaction_abort_leaves_no_done_state_or_records(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    assert submit(path, spec, raw_store, http_status=403)["state"] == "paused_blocked"
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER abort_attempt BEFORE INSERT ON attempts
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        submit(path, spec, raw_store, resume=True)
    pages, attempts = pilot._pages(path, spec)
    assert pages[0]["state"] == "paused_blocked" and pages[0]["records"] == "[]" and len(attempts) == 1


def test_bounded_retries_and_no_skips(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    assert submit(path, spec, raw_store, http_status=429)["state"] == "paused_blocked"
    with pytest.raises(ValueError, match="STOPPED"):
        submit(path, spec, raw_store)
    with pytest.raises(ValueError, match="STOPPED"):
        submit(path, spec, raw_store, page_no=2)
    assert submit(path, spec, raw_store, resume=True, http_status=502)["state"] == "retry"
    assert submit(path, spec, raw_store, resume=True, http_status=502)["state"] == "failed"
    with pytest.raises(ValueError, match="STOPPED"):
        submit(path, spec, raw_store, resume=True)


def test_campaign_identity_and_clock(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    with pytest.raises(ValueError, match="DATE"):
        submit(path, spec, raw_store, round_no=2)
    at = parse_instant("2026-12-01T09:00:00+08:00")
    with pytest.raises(ValueError, match="DATE"):
        submit(path, spec, raw_store, now=at - timedelta(minutes=1))
    with pytest.raises(ValueError, match="BACKDATING"):
        submit(path, spec, raw_store, now=at + timedelta(days=1))
    with pytest.raises(ValueError, match="SEQUENCE"):
        submit(path, spec, raw_store, page_no=2, declared_pages=2)
    submit(path, spec, raw_store)
    with pytest.raises(ValueError, match="ALREADY_COMMITTED"):
        submit(path, spec, raw_store, rows=[row("other")])
    with pytest.raises(ValueError, match="CAMPAIGN_CHANGED"):
        submit(path, campaign(district="二区"), raw_store)
    next_spec = campaign(window_from="2027-01-01", window_to="2027-01-07", campaign_id="pilot-q1")
    assert not submit(path, next_spec, raw_store)["replayed"]
    assert pilot.report(path, next_spec)["rounds"][0]["done"] == 1
    with pytest.raises(ValueError, match="CROSSES_QUARTERS"):
        campaign(window_from="2026-12-29", window_to="2027-01-04")


def test_partial_bridge_replay_presence_inactive_and_coverage(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    raw_store.import_catalog(CITY, [catalog(0, name="甲一期")])
    params = dict(rows=[row(), row("return"), row("withdrawn")], declared_count=3)
    submit(path, spec, raw_store, **params)
    assert submit(path, spec, raw_store, **params)["replayed"]
    assert pilot.report(path, spec)["latest_presence_status"]["one"] == "undetermined"
    assert len(pilot.bridge(path, spec, raw_store, now=NOW)) == 1
    second = dict(round_no=2, observed_at="2026-12-07T01:00:00Z", declared_count=3, declared_pages=2)
    submit(path, spec, raw_store, rows=[row("return"), row("withdrawn", listing_status="inactive")], **second)
    report = pilot.report(path, spec)
    assert report["rounds"][1]["next_page"] == 2 and report["latest_presence_status"]["one"] == "undetermined"
    submit(path, spec, raw_store, page_no=2, rows=[row("new", community_name="甲二期")], **second)
    report = pilot.report(path, spec)
    assert report["latest_presence_status"]["one"] == "not_seen" and not report["production_eligible"]
    assert (report["unique"], report["overlap"], report["new_in_second"]) == (4, 2, 1)
    assert len(pilot.bridge(path, spec, raw_store, now=NOW)) == 3
    assert all(x["replayed"] for x in pilot.bridge(path, spec, raw_store, now=NOW))
    with raw_store.read() as db:
        assert (
            db.execute(
                "SELECT listing_status FROM rent_observations WHERE source_listing_id='one'"
            ).fetchone()[0]
            == "active"
        )
        assert db.execute("SELECT count(*) FROM unmatched_observations").fetchone()[0] == 1
        batches = [b[0] for b in db.execute("SELECT batch_id FROM collection_batches WHERE status='partial'")]
        assert len(batches) == 3
    with pytest.raises(ValueError, match="BATCH_NOT_COMPLETE"):
        prepare_unit(
            raw_store,
            plan(*batches),
            network_from_data(tmp_path, minimal_topology()),
            [],
            ListingMatches(),
            now=NOW,
        )


@pytest.mark.parametrize("changes", [{"monthly_rent": 3800}, {"community_name": "另一小区"}])
def test_conflicting_cards_quarantine_both(tmp_path, raw_store, changes):
    path, spec = tmp_path / "pilot.db", campaign()
    result = submit(path, spec, raw_store, rows=[row(), row(**changes)], declared_count=2)
    assert result["metrics"]["anomalies"] == 2 and result["metrics"]["valid"] == 0
    assert not pilot.bridge(path, spec, raw_store, now=NOW)


def test_no_second_round_over_incomplete_first(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    for phase in (0, 1):
        if phase:
            submit(path, spec, raw_store, declared_pages=2)
        with pytest.raises(ValueError, match="FIRST_ROUND_INCOMPLETE"):
            submit(path, spec, raw_store, round_no=2, observed_at="2026-12-07T01:00:00Z")
        assert "MISSING_PAGES" in pilot.report(path, spec)["rounds"][0]["gaps"]


def test_match_diagnostics_keep_sparse_and_unmatched_in_denominator(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    raw_store.import_catalog(CITY, [catalog(0, name="甲一期"), catalog(2, name="乙")])
    first = [row(f"a{i}") for i in range(5)] + [
        row("b", community_name="乙"),
        row("c", community_name="甲二期"),
    ]
    submit(path, spec, raw_store, rows=first, declared_count=7)
    assert pilot.diagnose(path, spec, raw_store, now=NOW)["delta_at_least_six"] is None
    submit(
        path,
        spec,
        raw_store,
        round_no=2,
        observed_at="2026-12-07T01:00:00Z",
        rows=[row("a1"), row("a6"), row("b", community_name="乙", listing_status="inactive")],
        declared_count=3,
    )
    stats = pilot.diagnose(path, spec, raw_store, now=NOW)
    assert stats["first"]["2br"]["coordinate_rate"] == 6 / 7
    assert stats["combined"]["2br"]["levels"] == {"L1": 6, "L2": 0, "L3": 0, "L4": 1}
    assert stats["combined"]["2br"]["unmatched_names"] == {"甲二期": 1}
    assert stats["combined"]["1br"]["coordinate_rate"] is None
    assert stats["delta_at_least_six"] == {"1br": 0, "2br": 1}


@pytest.mark.parametrize("status", ["inactive", "unknown"])
def test_explicit_status_without_new_quote_supersedes_old_active(tmp_path, raw_store, status):
    path, spec = tmp_path / "pilot.db", campaign()
    raw_store.import_catalog(CITY, [catalog(0, name="甲一期")])
    submit(path, spec, raw_store)
    result = submit(
        path,
        spec,
        raw_store,
        round_no=2,
        observed_at="2026-12-07T01:00:00Z",
        rows=[row(listing_status=status, monthly_rent=None, area_sqm=None)],
    )
    assert result["metrics"]["valid"] == 1
    assert not pilot.diagnose(path, spec, raw_store, now=NOW)["combined"]["2br"]["active"]
    assert len(pilot.bridge(path, spec, raw_store, now=NOW)) == 2
    with raw_store.read() as db:
        payload = db.execute("SELECT normalized_payload_json FROM unmatched_observations").fetchone()[0]
        assert json.loads(payload)["listing_status"] == status


def test_phone_like_tokens_do_not_enter_page_store(tmp_path, raw_store):
    path, spec = tmp_path / "pilot.db", campaign()
    with pytest.raises(ValueError, match="POSSIBLE_PHONE_NUMBER"):
        submit(path, spec, raw_store, evidence_id="138-1234-5678")
    assert not path.exists()
    result = submit(
        path,
        spec,
        raw_store,
        declared_count=3,
        rows=[row("13812345678"), row("x", community_name="甲苑 138-1234-5678"), row()],
    )
    assert result["metrics"]["field_errors"] == 2
    assert b"13812345678" not in path.read_bytes() and b"138-1234-5678" not in path.read_bytes()
