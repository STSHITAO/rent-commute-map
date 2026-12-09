import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend.app.db.quality_gate import ListingMatches
from backend.app.db.release_files import atomic_json
from backend.app.db.release_reader import LocalReleaseSource, ReleaseUnavailable
from backend.app.main import create_app
from backend.tests.wp1_fixtures import CITY, NOW, batch, catalog, fill_unit, holdouts, ingest, metro_inputs, observation, plan
from backend.tests.wp2_fixtures import point, request_body, workplace


@pytest.mark.parametrize("start,end,accepted", [
    ("2026-12-01", "2026-12-06", False), ("2026-12-01", "2026-12-07", True),
    ("2026-11-24", "2026-12-07", True), ("2026-11-23", "2026-12-07", False),
    ("2026-09-28", "2026-10-04", False),
])
def test_sampling_window_validates_inclusive_length_and_quarter(start, end, accepted):
    if accepted:
        assert plan("batch", window_from=start, window_to=end).window_from.isoformat() == start
    else:
        with pytest.raises(ValueError, match="SAMPLING_WINDOW"):
            plan("batch", window_from=start, window_to=end)


@pytest.mark.parametrize("at,error", [
    ("2026-11-30T15:59:59Z", "OBSERVATION_OUTSIDE_SAMPLING_WINDOW"),
    ("2026-12-07T16:00:00Z", "OBSERVATION_OUTSIDE_SAMPLING_WINDOW"),
    ("2026-12-10T04:00:00Z", "OBSERVATION_OUTSIDE_BATCH_TIMESTAMPS"),
])
def test_utc_observation_windows_use_city_local_days_and_fail_transactionally(raw_store, at, error):
    raw_store.import_catalog(CITY, [catalog(0)])
    spec = batch("dates", started_at="2026-11-29T00:00:00Z")
    valid = observation("in-window", at="2026-11-30T16:00:00Z")
    with pytest.raises(ValueError, match=error):
        ingest(raw_store, spec, [valid, observation("out-of-window", at=at)])
    with raw_store.read() as db:
        assert db.execute("SELECT count(*) FROM collection_batches").fetchone()[0] == 0
    assert ingest(raw_store, spec, [valid])["matched"] == 1


def test_published_window_must_close_in_same_quarter():
    with pytest.raises(ValueError, match="SAME_QUARTER"):
        plan("old", window_from="2026-09-10", window_to="2026-09-17").check_publish_date(NOW.date())
    with pytest.raises(ValueError, match="SAME_QUARTER"):
        plan("present", window_from="2026-12-02", window_to="2026-12-09").check_publish_date(NOW.date())


def _manifest(publisher, release):
    return json.loads((publisher.releases / release / "release_manifest.json").read_bytes())


def _units(doc):
    return {row["layout"]: row for row in doc["rent_units"]}


def test_independent_layout_update_rolls_back_without_refreshing_dates(accepted_release, raw_store):
    before = _units(_manifest(accepted_release, "r1"))
    fill_unit(raw_store, "updated-two", "2br", at="2026-12-05T04:00:00Z", base_rent=5200)
    result = accepted_release.publish(
        "r2", store=raw_store, plans=[plan("updated-two", version="new-two")],
        holdouts=holdouts(rent=5200, prefix="independent"), matches=ListingMatches(), now=NOW + timedelta(days=1),
    )
    assert result["published"]
    after = _units(_manifest(accepted_release, "r2"))
    assert after["1br"] == before["1br"]
    assert after["2br"]["observed_to"] == "2026-12-05"
    assert after["2br"]["rent_version"] == "new-two"
    assert after["2br"]["published_at"] != before["2br"]["published_at"]
    source = LocalReleaseSource(accepted_release.root)
    assert source.pin().release_id == "r2"
    with pytest.raises(ValueError, match="RENT_VERSION_ALREADY_USED_FOR_UNIT"):
        accepted_release.publish(
            "reused", store=raw_store, plans=[plan("updated-two", version="two-initial")],
            holdouts=holdouts(rent=5200, prefix="independent"), matches=ListingMatches(), now=NOW + timedelta(days=2),
        )
    assert source.pin().release_id == "r2"
    accepted_release.rollback("r1", now=NOW + timedelta(days=2))
    rolled = source.pin()
    assert rolled.release_id == "r1"
    assert rolled.units[1].observed_to.isoformat() == before["2br"]["observed_to"]


def test_traffic_algorithm_updates_preserve_dates_and_suppress_obsolete_station_aggregates(accepted_release, catalog200):
    new_dir = accepted_release.root / "updated-traffic"
    update = metro_inputs(new_dir, catalog200, version="m2")
    assert accepted_release.publish(
        "traffic-only", traffic=update, traffic_dir=new_dir, algorithm_version="wp1-v2", now=NOW + timedelta(days=1),
    )["published"]
    before = _manifest(accepted_release, "r1")
    packaged = _manifest(accepted_release, "traffic-only")
    assert packaged["rent_units"] == before["rent_units"]
    assert packaged["assembled_at"] != before["assembled_at"]
    assert packaged["traffic"][CITY]["metro_version"] == "m2"
    latest = LocalReleaseSource(accepted_release.root).pin()
    grids, stations = latest.heatmap(latest.units[0])
    assert grids and not stations
    assert latest.units[0].coverage_metro_version == "m1"
    assert accepted_release.publish("algorithm-only", algorithm_version="wp1-v3", now=NOW + timedelta(days=2))["published"]
    assert _manifest(accepted_release, "algorithm-only")["rent_units"] == before["rent_units"]


@pytest.mark.parametrize("days,value", [(90, "current"), (91, "warning"), (120, "warning"), (121, "stale")])
def test_service_honors_90_91_120_121_boundaries_and_stale_heatmap(accepted_release, days, value):
    source = LocalReleaseSource(accepted_release.root)
    unit = source.pin().units[0]
    clock = lambda _: unit.observed_to + timedelta(days=days)
    app = create_app(registry=accepted_release.cities, release_source=source, clock=clock)
    with TestClient(app) as client:
        status = client.get("/api/v1/data/status", params={"city": CITY, "layout": "2br"}).json()
        assert status["rent_units"][0]["age_days"] == days
        assert status["rent_units"][0]["freshness"] == value
        body = client.post("/api/v1/optimize", json=request_body(workplace(at=point(9)))).json()
        assert body["metadata"]["freshness"] == value
        if days == 121:
            assert (body["status"], body["reason_code"]) == ("INSUFFICIENT_DATA", "UNIT_STALE")
            heatmap = client.get(f"/api/v1/cities/{CITY}/heatmap").json()
            assert heatmap["coarse_heatmap"] and {row["coverage"] for row in heatmap["coarse_heatmap"]} == {"stale"}
        else:
            assert ("RENT_FRESHNESS_WARNING" in body["metadata"]["warnings"]) == (value == "warning")


def test_invalid_traffic_and_corrupted_historical_bundle_do_not_move_pointer(accepted_release, catalog200):
    old_pointer = accepted_release.pointer.read_bytes()
    traffic_dir = accepted_release.root / "broken"
    traffic = metro_inputs(traffic_dir, catalog200, version="m2")
    traffic[CITY]["places_path"] = "../elsewhere.json"
    with pytest.raises(ValueError, match="INVALID_RELATIVE_ARTIFACT_PATH"):
        accepted_release.publish("escape", traffic=traffic, traffic_dir=traffic_dir, now=NOW)
    traffic[CITY]["places_path"] = "places.json"
    (traffic_dir / "places.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        accepted_release.publish("bad", traffic=traffic, traffic_dir=traffic_dir, now=NOW)
    assert accepted_release.pointer.read_bytes() == old_pointer
    assert accepted_release.publish("r2", algorithm_version="wp1-v2", now=NOW + timedelta(days=1))["published"]
    live = accepted_release.pointer.read_bytes()
    (accepted_release.releases / "r1" / "traffic" / CITY / "fare.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="RELEASE_ARTIFACT_CHECKSUM_MISMATCH"):
        accepted_release.rollback("r1", now=NOW + timedelta(days=1))
    assert accepted_release.pointer.read_bytes() == live
    with pytest.raises(ReleaseUnavailable):
        LocalReleaseSource(accepted_release.root).pin("r1")


def test_pointer_replace_failure_preserves_previous_and_immutable_sqlite(accepted_release, monkeypatch):
    old_pointer = accepted_release.pointer.read_bytes()
    from backend.app.db import release_files
    replace = release_files.os.replace

    def fail_pointer(source, target):
        if target == accepted_release.pointer:
            raise OSError("simulated atomic replacement failure")
        return replace(source, target)

    monkeypatch.setattr(release_files.os, "replace", fail_pointer)
    with pytest.raises(OSError, match="simulated"):
        accepted_release.publish("paused", algorithm_version="wp1-2", now=NOW)
    assert accepted_release.pointer.read_bytes() == old_pointer
    from contextlib import closing
    from backend.app.db.release_schema import open_readonly
    with closing(open_readonly(accepted_release.releases / "r1" / "rent_map.db")) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM communities")


def test_concurrent_http_request_uses_same_rent_and_traffic_snapshot(accepted_release, catalog200):
    pinned, resume = Event(), Event()
    original = LocalReleaseSource(accepted_release.root)

    class PausedSource:
        def pin(self, release_id=None):
            snapshot = original.pin(release_id)
            if release_id is None and not pinned.is_set():
                pinned.set()
                assert resume.wait(12)
            return snapshot

    app = create_app(registry=accepted_release.cities, release_source=PausedSource(), clock=lambda _: NOW.date())
    new_dir = accepted_release.root / "concurrent-traffic"
    traffic = metro_inputs(new_dir, catalog200, version="m2")
    endpoint = f"/api/v1/cities/{CITY}/heatmap"
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(client.get, endpoint)
        try:
            assert pinned.wait(12)
            assert accepted_release.publish(
                "new", traffic=traffic, traffic_dir=new_dir, now=NOW + timedelta(days=1),
            )["published"]
        finally:
            resume.set()
        previous = request.result(timeout=12).json()
        current = client.get(endpoint).json()
    assert (previous["release_id"], previous["metro_version"], previous["rent_version"]) == ("r1", "m1", "two-initial")
    assert previous["station_heatmap"]
    assert (current["release_id"], current["metro_version"], current["rent_version"]) == ("new", "m2", "two-initial")
    assert not current["station_heatmap"]


def test_operator_cli_repackage_and_rollback_without_raw_db(accepted_release, monkeypatch):
    import sys
    from datetime import datetime

    from backend.scripts import publish_release

    config_dir = accepted_release.root / "config-cli"
    config_dir.mkdir()
    atomic_json(config_dir / f"{CITY}.yaml", accepted_release.cities[CITY].model_dump(mode="json"))
    registry_path = accepted_release.root / "source-registry.yaml"
    atomic_json(registry_path, {"schema_version": 1, "sources": [
        row.model_dump(mode="json") for row in accepted_release.sources.values()
    ]})

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(days=5)

    monkeypatch.setattr(publish_release, "datetime", FixedClock)
    prefix = [
        "publish_release", "--root", str(accepted_release.root), "--config-dir", str(config_dir),
        "--sources", str(registry_path), "--raw-db", str(accepted_release.root / "absent.db"),
    ]
    monkeypatch.setattr(sys, "argv", [*prefix, "publish", "--release-id", "cli", "--algorithm-version", "wp1.1"])
    assert publish_release.main() == 0
    assert LocalReleaseSource(accepted_release.root).pin().release_id == "cli"
    monkeypatch.setattr(sys, "argv", [*prefix, "rollback", "--release-id", "r1"])
    assert publish_release.main() == 0
    assert LocalReleaseSource(accepted_release.root).pin().release_id == "r1"
