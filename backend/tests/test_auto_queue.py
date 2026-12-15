"""No live requests. Simulate partial caches, a paused source and abandoned searches."""

from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from backend.collection import name_search as ns
from web_demo import auto_queue
from web_demo.auto_queue import Queue

CFG = SimpleNamespace(city_id="fixture")


def home(cid, n=0, searchable=True):
    return dict(
        community_id=cid,
        name="小区" + cid,
        district="甲区",
        searchable=searchable,
        baseline_n=n,
        minutes=[19, 21],
    )


@pytest.fixture
def queue(monkeypatch):
    monkeypatch.setattr(
        ns, "sources", lambda city, mode: {"first": {}, "other": {}} if mode == "entire" else {}
    )
    monkeypatch.setattr(ns, "pages", lambda *args: {})
    monkeypatch.setattr(ns, "lookup", lambda *args, **kwargs: pytest.fail("Unexpected network request"))
    q = Queue()
    try:
        yield q
    finally:
        q.close()


def finished(queue, token):
    deadline = monotonic() + 3
    while (status := queue.status(token))["running"]:
        assert monotonic() < deadline, status
        Event().wait(0.005)
    return status


def test_only_missing_unique_names_are_queued_and_empty_pages_are_reused(queue, monkeypatch):
    calls = {"first": [], "other": []}
    cache = {("first", "A"): [], ("other", "A"): [], ("first", "B"): []}

    def pages(city, mode, rows):
        return {
            r["community_id"]: [
                dict(source=s, rows=cache[s, r["community_id"]])
                for s in calls
                if (s, r["community_id"]) in cache
            ]
            for r in rows
        }

    def lookup(cfg, mode, row, source, wait):
        assert wait and mode == "entire" and set(row) == {"community_id", "name", "district", "searchable"}
        cid = row["community_id"]
        calls[source].append(cid)
        cache[source, cid] = [{"monthly_rent": 3500}] if cid == "B" else []
        return "done"

    monkeypatch.setattr(ns, "pages", pages)
    monkeypatch.setattr(ns, "lookup", lookup)
    rows = [home("A"), home("B"), home("B"), home("known", 1), home("ambiguous", searchable=False), home("C")]
    status = finished(queue, queue.start(CFG, "entire", rows))
    assert calls == {"first": ["C"], "other": ["B", "C"]}
    assert (status["done"], status["total"], status["cached"], status["skipped"]) == (3, 3, 1, 1)
    assert status["revision"] == 1 and status["failed"] == []
    again = finished(queue, queue.start(CFG, "entire", rows))
    assert again["cached"] == 3 and again["revision"] == 0
    assert calls == {"first": ["C"], "other": ["B", "C"]}


def test_no_provider_or_no_gaps_do_not_issue_requests(queue):
    unsupported = queue.status(queue.start(CFG, "shared", [home("A")]))
    assert unsupported["unsupported"] and not unsupported["running"] and unsupported["done"] == 0
    empty = queue.status(queue.start(CFG, "entire", [home("A", 3)]))
    assert empty["total"] == 0 and not empty["running"]


def test_busy_source_does_not_block_other_source_or_count_missing_pages(queue, monkeypatch):
    calls = {"first": [], "other": []}

    def lookup(cfg, mode, row, source, wait):
        cid = row["community_id"]
        calls[source].append(cid)
        if source == "first":
            return "busy"
        if cid == "C":
            raise ValueError("Unrecognized page")
        return "done"

    monkeypatch.setattr(ns, "lookup", lookup)
    status = finished(queue, queue.start(CFG, "entire", [home(c) for c in "ABCD"]))
    assert calls == {"first": ["A"], "other": ["A", "B", "C"]}
    assert status["failed"] == ["first", "other"]
    assert (status["done"], status["blocked"], status["revision"]) == (2, 2, 0)


@pytest.mark.parametrize("expire", [True, False])
def test_cancellation_or_no_poll_stops_the_remaining_search(queue, monkeypatch, expire):
    now = [monotonic()]
    monkeypatch.setattr(auto_queue, "monotonic", lambda: now[0])
    monkeypatch.setattr(ns, "sources", lambda *args: {"one": {}})
    entered, resume = Event(), Event()
    calls = []

    def lookup(cfg, mode, row, source, wait):
        calls.append(row["community_id"])
        entered.set()
        assert resume.wait(3)
        return "done"

    monkeypatch.setattr(ns, "lookup", lookup)
    token = queue.start(CFG, "entire", [home("A"), home("B")])
    try:
        assert entered.wait(3)
        assert queue.status(token)["running"]
        if expire:
            now[0] += 91
        else:
            queue.cancel(token)
        assert queue.status(token) is None
    finally:
        resume.set()
    assert finished(queue, queue.start(CFG, "entire", [home("C")]))["done"] == 1
    assert calls == ["A", "C"]


def test_reading_precomputed_prices_skips_other_sources_and_recent_empty_pages(queue, monkeypatch):
    now = ns.time.time()
    index = {
        "A": {"mean": 2500, "checked": {"first": now}},
        "B": {"mean": None, "checked": {"first": now - 2 * 86400, "other": now}},
        "C": {"mean": None, "checked": {"first": now, "other": now - 8 * 86400}},
    }
    calls = []

    def lookup(cfg, mode, row, source, wait):
        calls.append((row["community_id"], source))
        return "priced"

    monkeypatch.setattr(ns, "lookup", lookup)
    result = finished(queue, queue.start(CFG, "entire", [home(k) for k in index], index=index))
    assert calls == [("C", "other")]
    assert result["cached"] == 2 and result["done"] == 3 and result["revision"] == 1
