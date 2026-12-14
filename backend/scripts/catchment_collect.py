"""Low-frequency public lists, disjoint room-let and entire-unit slices."""

import argparse
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from backend.app.db.release_files import atomic_json
from backend.collection.client import BASE, collect
from backend.collection.entities import read
from backend.collection.paths import PLAN
from backend.collection.plans import jobs, plans


def run_source(city, scope, source, run):
    root = BASE / "multi/pages" / run / source
    root.mkdir(parents=True, exist_ok=True)
    log = root / "attempts.json"
    previous = read(log) if log.exists() else []
    old = {(x["district"], x["mode"], x["rooms"], x.get("label"), x["page"]): x for x in previous}
    empty_page = "All cards failed structured extraction"
    # An isolated timeout or a server clamping an out-of-range page ends that slice only.
    slice_only = {empty_page, "SHANGHAI_PAGE_MISMATCH", "ReadTimeout"}
    timeouts = sum(x["status"] == "ReadTimeout" for x in previous)
    if timeouts >= 2 or any(x.get("halt") and x["status"] not in slice_only for x in previous):
        return False
    stopped, seen = set(), defaultdict(set)
    last, results = 0, []
    with requests.Session() as session:
        session.trust_env = False
        for plan, directory, rooms, page in jobs(city, scope, source):
            spec = plan["sources"][source]
            mode = spec["requested_mode"]
            k = plan["district"], mode, rooms, spec.get("focus_label")
            if k in stopped:
                continue
            path = root.parent / directory / f"{source}-{rooms or 'all'}br-{page:03}.json"
            state = dict(district=k[0], mode=mode, rooms=rooms, page=page, label=k[3])
            saved = old.get((*k, page))
            cached = path.exists()
            if not cached and saved and saved.get("stop"):
                if saved["status"] in slice_only:
                    saved.pop("halt", None)
                results.append(saved)
                stopped.add(k)
                continue
            if not cached:
                time.sleep(max(0, last + max(3, spec.get("interval_seconds", 3)) - time.monotonic()))
            try:
                ok = collect(plan, source, run + "/" + directory, 1, page, session=session)
                if not ok:
                    raise ValueError("HTTP_404")
                data = read(path)
                ids = {r["source_listing_id"] for r in data["rows"]}
                new_ids = ids - seen[k]
                state.update(status="ok", new_on_slice=len(new_ids), **data["metrics"])
                if not new_ids:
                    state.update(status="repeat_or_empty", stop=True)
                else:
                    state.update(file=path.relative_to(root.parent).as_posix())
                seen[k].update(ids)
                if state["cards"] < spec.get("page_size", 10):
                    state["stop"] = True
            except (ValueError, requests.RequestException) as exc:
                kind = str(exc) if type(exc) is ValueError else type(exc).__name__
                state.update(status=kind[:70], stop=True)
                timeouts += int(kind == "ReadTimeout")
                if timeouts >= 2 or kind not in slice_only | {
                    "No listing cards",
                    "HTTP_404",
                    "HOUSE365_PAGE_MISMATCH",
                    "Unexpected active filter p",
                    "TEMPORARY_503",
                    "PROJECT_FILTER_MISMATCH",
                }:
                    state["halt"] = True
            if not cached:
                last = time.monotonic()
            results.append(state)
            if state.get("stop"):
                stopped.add(k)
            if not cached or not saved:
                print(source, k, page, state["status"], flush=True)
                atomic_json(log, results)
            if state.get("halt"):
                return False
    atomic_json(log, results)
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--plan", type=Path, default=PLAN)
    p.add_argument("--run", required=True)
    p.add_argument("--source", nargs="+")
    a = p.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", a.run):
        p.error("Invalid run")
    work = [
        (city, scope, source, a.run)
        for city, scope in plans(a.plan).items()
        for source in scope["sources"]
        if not a.source or source in a.source
    ]
    if not work or len(set(t[2] for t in work)) != len(work):
        p.error("Select unique sources")
    with ThreadPoolExecutor(max_workers=3) as pool:
        done = [pool.submit(run_source, *args) for args in work]
        results = [f.result() for f in done]
    return int(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
