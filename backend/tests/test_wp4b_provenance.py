"""Offline provenance checks. The synthetic data here are never release evidence."""

from datetime import date

import pytest

from backend.app.config.source_registry import SourceRegistry
from backend.app.db.quality_gate import ListingMatches, verify_holdouts
from backend.app.db.raw_store import _Catalog
from backend.app.db.rent_contract import parse_instant
from backend.scripts.validate_metro_truth import truth_provenance
from backend.tests.test_metro_truth_validation import truth_fixture
from backend.tests.wp1_fixtures import CITY, NOW, catalog, config, holdouts, plan, source_registry


@pytest.fixture
def trips():
    _, truth = truth_fixture([0] * 100)
    for i, row in enumerate(truth["cases"]):
        row.update(
            observed_at="2026-12-03T08:00:00+08:00",
            evidence_id=f"trip-{i}",
            area=("core", "outer")[i % 2],
            distance_band=("short", "long")[i % 2],
            transfers=("0", "1", "2+")[i % 3],
            lines=("a", "b")[i % 2],
            home_walk_band=("near", "far")[i % 2],
            work_walk_band=("far", "near")[i % 2],
            time_condition="weekday_am",
        )
    return truth, {"city": CITY, "version": "calibration-v1", "cases": []}


def test_traffic_independence_requires_explicit_calibration_ledger_and_complete_records(trips):
    truth, ledger = trips
    assert not truth_provenance(truth, None, now=NOW)["independence_checked"]
    result = truth_provenance(truth, ledger, now=NOW)
    assert result["independence_checked"] and result["stratum_counts"]["transfers"] == 3
    truth["cases"][0]["time_condition"] = " "
    result = truth_provenance(truth, ledger, now=NOW)
    assert not result["independence_checked"] and result["missing_provenance_count"] == 1


@pytest.mark.parametrize("field", ["case_id", "evidence_id", "home"])
def test_calibration_overlap_rejected_even_if_other_identifiers_differ(trips, field):
    truth, ledger = trips
    first = truth["cases"][0]
    training = {**first, "case_id": "train", "evidence_id": "train-proof", "home": dict(first["home"])}
    training["home"]["lat"] += 0.03
    training[field] = first[field]  # All fixture trips end at the same workplace.
    ledger["cases"].append(training)
    with pytest.raises(ValueError, match="Calibration overlap"):
        truth_provenance(truth, ledger, now=NOW)


def test_traffic_future_and_insufficient_strata(trips):
    truth, ledger = trips
    for row in truth["cases"]:
        row["transfers"] = "0"
    assert not truth_provenance(truth, ledger, now=NOW)["independence_checked"]
    truth["cases"][0]["observed_at"] = "2026-12-09T12:00:01+08:00"
    with pytest.raises(ValueError, match="Future traffic evidence"):
        truth_provenance(truth, ledger, now=NOW)


def test_validation_authorization_starts_at_local_midnight():
    registry = source_registry()
    validator = registry["source_b"].model_copy(update={"verified_on": date(2026, 12, 4)})
    sources = SourceRegistry([registry["source_a"], validator])

    def verify(at):
        sample = holdouts(count=1)[0].model_copy(update={"observed_at": parse_instant(at)})
        return verify_holdouts(
            [sample],
            sources,
            ListingMatches(),
            set(),
            NOW.date(),
            {"c000": 5000},
            plan=plan("train"),
            config=config(),
            training_sources={"source_a"},
        )

    assert verify("2026-12-03T16:00:00Z") == (1, 0.0, ["source_b"])
    with pytest.raises(ValueError, match="SOURCE_NOT_APPROVED"):
        verify("2026-12-03T15:59:59Z")


@pytest.mark.parametrize("identity", [None, "c000"])
def test_conflicting_subdistrict_blocks_names_and_ids(raw_store, identity):
    raw_store.import_catalog(CITY, [{**catalog(0, name="花园"), "subdistrict": "甲街道"}])
    with raw_store.read() as db:
        matcher = _Catalog(db, CITY, 200)
        row = dict(community_id=identity, district="一区", community_name="花园", subdistrict="甲街道")
        assert matcher.match(row, None)["community_id"] == "c000"
        row["subdistrict"] = "乙街道"
        assert matcher.classify(row, None) == ("L4", ())
        assert matcher.match(row, None) is None
