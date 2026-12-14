"""Exercise the real release boundary using only disposable offline input."""

import json
from datetime import timedelta

import pytest

from backend.app.db import production_preflight as checks
from backend.app.db.quality_gate import ListingMatches
from backend.app.db.release_files import atomic_json, checksum
from backend.app.db.release_publisher import ReleasePublisher
from backend.app.db.release_reader import LocalReleaseSource
from backend.scripts.release_audit import open_release
from backend.tests.wp1_fixtures import NOW, fill_unit, holdouts, plan


@pytest.fixture
def pending(tmp_path, raw_store, transport):
    fill_unit(raw_store, "batch", "2br")
    publisher = ReleasePublisher(tmp_path, raw_store.cities, raw_store.sources)
    inputs = dict(
        store=raw_store,
        plans=[plan("batch")],
        holdouts=holdouts(),
        matches=ListingMatches(),
        traffic=transport[1],
        traffic_dir=transport[0],
        algorithm_version="wp4b",
    )
    result = publisher.publish("candidate", **inputs, prepare_only=True, now=NOW)
    private = checks.candidate_root(tmp_path, "candidate")
    bound = json.loads((private / "binding.json").read_bytes())
    assert result["prepared"] and not result["published"] and result["binding_sha256"] == checks.digest(bound)
    assert bound["manifest_sha256"] == checksum(private / "releases/candidate/release_manifest.json")
    assert next(iter(bound["units"].values()))["observation_days"] == ["2026-12-03"]
    assert LocalReleaseSource(tmp_path).pin() is None
    assert not publisher.pointer.exists() and not (publisher.releases / "candidate").exists()
    return publisher, private, inputs, bound


def test_candidate_rebuild_and_required_review(pending):
    publisher, private, inputs, bound = pending
    audited = open_release(private / "releases", "candidate", publisher.cities, publisher.sources, now=NOW)
    assert audited.release_guard_passed and not audited.publication_verified and audited.fixture
    with pytest.raises(ValueError, match="PREFLIGHT_MISSING_OR_INVALID_EVIDENCE"):
        publisher.publish("candidate", **inputs, now=NOW + timedelta(minutes=2))
    with pytest.raises(ValueError, match="PREFLIGHT_REBUILD_MISMATCH"):
        publisher.publish("candidate", **{**inputs, "algorithm_version": "different"}, now=NOW)
    with pytest.raises(ValueError, match="PREFLIGHT_PREPARE_AGAIN"):
        publisher.publish("candidate", **inputs, now=NOW + timedelta(days=1))
    approval = dict(
        binding_sha256=checks.digest(bound), reviewer="qa", reports={k: {} for k in bound["units"]}
    )
    atomic_json(private / "approval.json", approval)
    with pytest.raises(ValueError, match="PREFLIGHT_REPORT_SET"):
        publisher.publish("candidate", **inputs, now=NOW)
    with pytest.raises(ValueError, match="PREFLIGHT_BINDING"):
        publisher.publish("candidate", **{**inputs, "holdouts": holdouts(prefix="other")}, now=NOW)
    assert not publisher.pointer.exists() and not list(publisher.releases.iterdir())
    assert not list(publisher.receipts.iterdir())


@pytest.mark.parametrize("day,reason", [(21, "MISSING_OR_INVALID_EVIDENCE"), (22, "LATE_FIRST_RELEASE")])
def test_fourteen_day_first_release_boundary(pending, day, reason):
    publisher, private, _, bound = pending
    directory = private / "releases/candidate"
    manifest = json.loads((directory / "release_manifest.json").read_bytes())
    manifest["rent_units"][0]["published_at"] = f"2026-12-{day}T01:00:00Z"
    with pytest.raises(ValueError, match="PREFLIGHT_" + reason):
        checks.verify(publisher, directory, manifest, bound)


def test_rollback_rechecks_proof_and_preserves_pointer(accepted_release):
    publisher = accepted_release
    assert publisher.publish("next", algorithm_version="v2", now=NOW)["published"]
    original = publisher.pointer.read_bytes()
    ledger = publisher._ledger("r1")
    atomic_json(ledger, {**json.loads(ledger.read_bytes()), "approval_sha256": "0" * 64})
    with pytest.raises(ValueError, match="PREFLIGHT_HISTORY_MISMATCH"):
        publisher.rollback("r1", now=NOW)
    assert publisher.pointer.read_bytes() == original
