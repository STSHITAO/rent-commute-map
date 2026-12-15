"""Deterministic local precomputation, scheduling, expiry and isolated source errors."""

import json
import sys
from datetime import datetime, timezone
from threading import Barrier
from types import SimpleNamespace

import pytest

from backend.scripts import refresh_rents as refresh


def row(key, price=None, day=None, **kwargs):
    return dict(
        community_id=key,
        name="示例小区",
        district="示例区",
        mean=price,
        n=3 if price is not None else 0,
        observed_to=day,
        **{"checked": {}, "searchable": True, **kwargs},
    )


@pytest.fixture
def towns(monkeypatch, tmp_path):
    sources = {"entire": {"one": {"seconds": 4}, "second": {"seconds": 9}}, "shared": {"one": {"seconds": 4}}}
    monkeypatch.setattr(refresh.ns, "sources", lambda key, mode: sources[mode])
    monkeypatch.setattr(refresh.ns, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(refresh.ns, "lookup", lambda *a, **k: pytest.fail("Unexpected external request"))
    access = SimpleNamespace(walks=lambda point, limit: SimpleNamespace(min=lambda: point))
    return {
        "town": SimpleNamespace(
            cfg=SimpleNamespace(city_id="town", timezone="Asia/Shanghai"),
            points={"far": 35, "near": 4, "stale": 1},
            routing=SimpleNamespace(access=access),
        )
    }


def test_due_and_order_without_dropping_remote_or_unpriced(towns):
    now = datetime(2026, 12, 15, 8, tzinfo=timezone.utc)
    items = [
        row("near"),
        row("far"),
        row("ambiguous", searchable=False),
        row("priced", 3100, "2026-12-09"),
        row("stale", 2300, "2026-12-08"),
        row("empty", checked={"one": now.timestamp() - 604799}),
        row("expired", checked={"one": now.timestamp() - 604800}),
    ]
    groups = {("town", "entire"): items, ("town", "shared"): [row("room")]}
    plan = refresh.schedule(towns, groups, now)
    assert [key for _, _, key in plan["one"]] == ["near", "room", "far", "stale", "expired"]
    assert [key for _, _, key in plan["second"]] == ["near", "far", "empty", "expired", "stale"]
    assert refresh.coverage(items)["missing"] == 5


def test_dry_run_and_per_site_limits_with_shared_products(towns, monkeypatch, tmp_path):
    monkeypatch.setattr(refresh.rent_index, "sync", lambda city, mode: [row("far"), row("near")])
    dry = refresh.run(towns)
    assert dry["state"] == "ready" and dry["sources"]["one"]["planned"] == 4
    assert not (tmp_path / "refresh-status.json").exists()
    calls = {"one": [], "second": []}

    def mock(cfg, mode, item, source, *, wait, background):
        assert wait and background
        calls[source].append((mode, item["community_id"]))
        return "busy" if source == "second" else "done"

    monkeypatch.setattr(refresh.ns, "lookup", mock)
    report = refresh.run(towns, collect=True, limit=2)
    assert calls == {"one": [("entire", "near"), ("shared", "near")], "second": [("entire", "near")]}
    a, b = report["sources"]["one"], report["sources"]["second"]
    assert (a["state"], a["requests"], a["remaining"]) == ("source_limit", 2, 2)
    assert (b["state"], b["requests"], b["remaining"]) == ("busy", 0, 2)
    saved = (tmp_path / "refresh-status.json").read_text(encoding="utf-8")
    assert json.loads(saved) == report and "示例" not in saved


def test_time_budget_and_single_source_failure_do_not_skip_final_sync(towns, monkeypatch):
    clock = [0]
    entered = Barrier(2, timeout=3)
    monkeypatch.setattr(refresh, "monotonic", lambda: clock[0])

    def observe(city, mode):
        return [row("near", 2300 if clock[0] else None), row("far")]

    def fetch(cfg, mode, item, source, *, wait, background):
        entered.wait()
        if source == "second":
            raise ValueError("Never include page contents")
        clock[0] = 61
        return "done"

    monkeypatch.setattr(refresh.rent_index, "sync", observe)
    monkeypatch.setattr(refresh.ns, "lookup", fetch)
    result = refresh.run(towns, collect=True, minutes=1)
    assert result["sources"]["one"]["state"] == "time_limit"
    assert result["sources"]["second"]["state"] == "failed"
    assert result["sources"]["second"]["error"] == "ValueError"
    assert result["products"]["town"]["entire"]["coverage_pct"] == 50
    assert "page contents" not in str(result)


def test_read_checkpoint_without_loading_network_or_inventory(towns, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "argv", ["refresh_rents", "--status"])
    monkeypatch.setattr(refresh.rent_index, "open_inventory", lambda: pytest.fail("Unnecessary full rebuild"))
    (tmp_path / "refresh-status.json").write_text('{"state":"running"}', encoding="utf-8")
    refresh.main()
    assert json.loads(capsys.readouterr().out) == {"state": "running"}


def test_failed_request_does_not_block_untouched_neighborhoods_next_run(towns):
    now = datetime.now(timezone.utc)
    groups = {("town", "entire"): [row("near"), row("far")]}
    refresh.failed_attempts(("one", "town", "entire", "near"))
    plan = refresh.schedule(towns, groups, now, refresh.failed_attempts())
    assert [k for _, _, k in plan["one"]] == ["far", "near"]
    assert [k for _, _, k in plan["second"]] == ["near", "far"]
