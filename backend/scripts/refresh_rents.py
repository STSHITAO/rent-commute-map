"""Precompute the local community price index; remote reads require --collect."""

import argparse
import json
import logging
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from datetime import date, datetime, timezone
from itertools import zip_longest
from math import inf
from time import monotonic

from backend.app.db.release_files import atomic_json, locked_file
from backend.app.db.rent_contract import local_day, timestamp
from backend.collection import name_search as ns
from backend.collection import rent_index

LOG = logging.getLogger(__name__)
MODES = ("entire", "shared")
REFRESH_DAYS = rent_index.REFRESH_DAYS


def due(row, source, now, day):
    """An explicit empty page also has a cooldown. An unavailable site never writes one."""
    if not row["searchable"]:
        return False
    known = row["observed_to"]
    if row["mean"] is not None and known and (day - date.fromisoformat(known)).days < REFRESH_DAYS:
        return False
    checked = row["checked"].get(source)
    return checked is None or now.timestamp() - checked >= REFRESH_DAYS * 86400


def inventory(cities):
    return {(key, mode): rent_index.sync(city, mode) for key, city in cities.items() for mode in MODES}


def failed_attempts(attempt=None):
    # Never cache a failed request as an empty page. Move it behind untried names next time.
    with closing(ns.connect()) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS failed_refresh(
            source TEXT, city TEXT, mode TEXT, cid TEXT, at REAL, PRIMARY KEY(source,city,mode,cid))""")
        if attempt:
            db.execute(
                "INSERT OR REPLACE INTO failed_refresh VALUES(?,?,?,?,?)",
                (*attempt, datetime.now(timezone.utc).timestamp()),
            )
            return
        return {(s, c, m, i): at for s, c, m, i, at in db.execute("SELECT * FROM failed_refresh")}


def schedule(cities, groups, now, failed=None):
    streams = defaultdict(list)
    walks = {}
    for (key, mode), rows in groups.items():
        city = cities[key]
        day = local_day(now, city.cfg)
        for source in ns.sources(key, mode):
            ranked = []
            for row in rows:
                if not due(row, source, now, day):
                    continue
                cid = row["community_id"]
                if (key, cid) not in walks:
                    point = getattr(city, "points", {}).get(cid)
                    access = getattr(getattr(city, "routing", None), "access", None)
                    # Access changes the order only. Remote neighborhoods are still in the queue.
                    walks[key, cid] = float(access.walks(point, 15).min()) if access and point else inf
                last_try = (failed or {}).get((source, key, mode, cid), 0)
                priority = (
                    max(row["checked"].get(source, 0), last_try),
                    row["mean"] is not None,
                    walks[key, cid],
                    cid,
                )
                ranked.append((priority, (key, mode, cid)))
            streams[source].append([job for _, job in sorted(ranked)])
    # Interleave products and cities on a shared host instead of launching competing workers.
    return {
        source: deque(job for group in zip_longest(*parts) for job in group if job is not None)
        for source, parts in streams.items()
    }


def coverage(rows):
    total = len(rows)
    priced = sum(r["mean"] is not None for r in rows)
    return dict(
        total=total,
        priced=priced,
        missing=total - priced,
        at_least_three=sum(r["n"] >= 3 for r in rows),
        coverage_pct=round(100 * priced / total, 2) if total else None,
    )


def run(cities, *, collect=False, minutes=180, limit=None):
    started = monotonic()
    deadline = started + minutes * 60
    now = datetime.now(timezone.utc)
    groups = inventory(cities)
    jobs = schedule(cities, groups, now, failed_attempts())
    stats = {}
    for source, tasks in jobs.items():
        interval = sum(ns.sources(key, mode)[source]["seconds"] for key, mode, _ in tasks)
        stats[source] = dict(
            state="ready",
            planned=len(tasks),
            remaining=len(tasks),
            interval_seconds_total=interval,
            requests=0,
            completed=0,
            cached=0,
            unsupported=0,
            skipped=0,
        )
    report = dict(started_at=timestamp(now), sources=stats)
    latest = {}

    def checkpoint(state, rows):
        report["state"] = state
        report["updated_at"] = timestamp(datetime.now(timezone.utc))
        report["elapsed_seconds"] = round(monotonic() - started, 1)
        report["products"] = {key: {mode: coverage(rows[key, mode]) for mode in MODES} for key in cities}
        latest.update(
            ((key, mode, r["community_id"]), r) for (key, mode), items in rows.items() for r in items
        )
        if collect:
            atomic_json(ns.ROOT_DIR / "refresh-status.json", report)

    checkpoint("running" if collect else "ready", groups)
    if not collect:
        return report

    pending = {}
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:

        def submit(source):
            summary = stats[source]
            tasks = jobs[source]
            while tasks:
                if monotonic() >= deadline or (limit and summary["requests"] >= limit):
                    summary["state"] = "time_limit" if monotonic() >= deadline else "source_limit"
                    return
                key, mode, cid = tasks.popleft()
                row = latest[key, mode, cid]
                cfg = cities[key].cfg
                stamp = datetime.now(timezone.utc)
                if not due(row, source, stamp, local_day(stamp, cfg)):
                    summary["skipped"] += 1
                    summary["remaining"] -= 1
                    continue
                task = pool.submit(ns.lookup, cfg, mode, row, source, wait=True, background=True)
                pending[task] = (source, key, mode, cid)
                summary["state"] = "running"
                return
            summary["state"] = "complete"

        for source in jobs:
            submit(source)
        next_sync = monotonic() + 60
        while pending:
            ready, _ = wait(pending, timeout=max(0, next_sync - monotonic()), return_when=FIRST_COMPLETED)
            if monotonic() >= next_sync:
                checkpoint("running", inventory(cities))
                next_sync = monotonic() + 60
            for task in ready:
                attempt = pending.pop(task)
                source = attempt[0]
                summary = stats[source]
                try:
                    status = task.result()
                except Exception as exc:
                    status = "failed"
                    summary["error"] = type(exc).__name__
                if status in {"failed", "unsupported"}:
                    failed_attempts(attempt)
                if status in {"done", "failed"}:
                    summary["requests"] += 1
                if status not in {"done", "cached", "unsupported"}:
                    summary["state"] = status
                    continue
                summary["completed" if status == "done" else status] += 1
                summary["remaining"] -= 1
                submit(source)
    checkpoint("finished", inventory(cities))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--collect", action="store_true")
    action.add_argument(
        "--status", action="store_true", help="Show the last refresh checkpoint without fetching"
    )
    parser.add_argument("--minutes", type=int, default=180)
    parser.add_argument("--limit-per-source", type=int)
    args = parser.parse_args()
    if not 1 <= args.minutes <= 600 or (args.limit_per_source is not None and args.limit_per_source < 1):
        parser.error("Choose 1–600 minutes and a positive request limit")
    ns.ROOT_DIR.mkdir(parents=True, exist_ok=True)
    status = ns.ROOT_DIR / "refresh-status.json"
    if args.status and status.exists():
        print(status.read_text(encoding="utf-8").strip())
        return
    if args.collect:
        # cmd.exe redirection exclusively locks logs before the job can check the worker lock.
        logging.basicConfig(
            filename=ns.ROOT_DIR / "refresh-events.log",
            encoding="utf-8",
            format="%(asctime)s %(levelname)s %(message)s",
        )
        LOG.setLevel(logging.INFO)
    with ExitStack() as stack:
        try:
            stack.enter_context(locked_file(ns.ROOT_DIR / "refresh.lock"))
        except (BlockingIOError, PermissionError):
            LOG.info("Skipped refresh: worker lock busy")
            print(json.dumps({"state": "locked"}))
            return
        if args.collect:
            LOG.info("Starting refresh with a %s minute budget", args.minutes)
        result = run(
            rent_index.open_inventory(),
            collect=args.collect,
            minutes=args.minutes,
            limit=args.limit_per_source,
        )
        if args.collect:
            LOG.info("Finished refresh in %s seconds", result["elapsed_seconds"])
        print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
