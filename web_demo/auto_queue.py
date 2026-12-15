"""Local, demand-driven price searches. The queue never receives the user's destinations."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import Event, Lock
from time import monotonic

from backend.collection import name_search as ns
from backend.collection.rent_index import REFRESH_DAYS


@dataclass
class _Job:
    cfg: object
    mode: str
    total: int
    skipped: int
    todo: dict[str, deque]
    checked: set[str]
    cached: int
    failed: set[str] = field(default_factory=set)
    interrupted: set[str] = field(default_factory=set)
    revision: int = 0
    touched: float = field(default_factory=lambda: monotonic())
    stop: Event = field(default_factory=Event)

    def progress(self):
        pending = {r["community_id"] for items in self.todo.values() for r in items}
        # A partial result is usable if at least one source actually answered.
        done = len(self.checked - pending)
        blocked = len(self.interrupted - self.checked - pending)
        excluded = self.total - len(pending) - done - blocked if self.todo else 0
        return dict(
            running=bool(pending),
            total=self.total,
            done=done,
            cached=self.cached,
            revision=self.revision,
            failed=sorted(self.failed),
            blocked=blocked,
            unsupported=not self.todo,
            skipped=self.skipped + excluded,
        )


class Queue:
    """One serial worker per source. Yield between names so concurrent searches share each worker."""

    def __init__(self, idle_seconds=90):
        self._lock = Lock()
        self._idle = idle_seconds
        self._jobs = {}
        self._workers = {}
        self._available = {}
        self._closed = False

    def _live(self, token):
        job = self._jobs.get(token)
        if job and monotonic() - job.touched > self._idle:
            self._jobs.pop(token).stop.set()
            return None
        return job

    def start(self, cfg, mode, rows, *, index=None):
        missing = {r["community_id"]: r for r in rows if r["baseline_n"] == 0}
        public = [
            {k: r[k] for k in ("community_id", "district", "name", "searchable")}
            for r in missing.values()
            if r["searchable"]
        ]
        sources = ns.sources(cfg.city_id, mode)
        pages = ns.pages(cfg.city_id, mode, public) if index is None and sources and public else {}
        todo = {s: deque() for s in sources}
        checked = set()
        cached = 0
        for row in public:
            cid = row["community_id"]
            if index is None:
                hits = {p["source"] for p in pages.get(cid, ())}
            else:
                item = index[cid]
                if item["mean"] is not None:
                    checked.add(cid)
                    cached += 1
                    continue
                hits = {
                    s for s, at in item["checked"].items() if 0 <= ns.time.time() - at < REFRESH_DAYS * 86400
                }
            if hits:
                checked.add(cid)
                cached += hits >= sources.keys()
            for source in sources.keys() - hits:
                todo[source].append(row)
        token = token_urlsafe(24)
        job = _Job(cfg, mode, len(public), len(missing) - len(public), todo, checked, cached)
        with self._lock:
            if self._closed:
                raise RuntimeError("Search queue closed")
            for old in list(self._jobs):
                self._live(old)
            self._jobs[token] = job
            for source, items in todo.items():
                if items:
                    if source not in self._workers:
                        self._workers[source] = ThreadPoolExecutor(max_workers=1)
                    self._workers[source].submit(self._step, token, source)
        return token

    def _step(self, token, source):
        with self._lock:
            job = self._live(token)
            if not job:
                return
            row = job.todo[source][0]
            delay = self._available.get(source, 0) - monotonic()
        # Make the normal inter-request pause interruptible. SQLite also gates other processes.
        if delay > 0 and job.stop.wait(delay):
            return
        with self._lock:
            if not self._live(token):
                return
        revision = False
        try:
            result = ns.lookup(job.cfg, job.mode, row, source, wait=True)
            if result == "priced":
                revision = True
            elif result in ("done", "cached"):
                page = ns.pages(job.cfg.city_id, job.mode, [row]).get(row["community_id"], ())
                revision = any(p["rows"] for p in page if p["source"] == source)
        except Exception:
            # A worker must always settle its source, even on a cache or adapter error.
            result = "failed"
        with self._lock:
            if result == "done":
                seconds = ns.sources(job.cfg.city_id, job.mode)[source].get("seconds", 0)
                self._available[source] = monotonic() + seconds
            if not self._live(token):
                return
            items = job.todo[source]
            if result not in ("done", "cached", "priced", "unsupported"):
                job.failed.add(source)
                job.interrupted.update(r["community_id"] for r in items)
                items.clear()
                return
            items.popleft()
            if result != "unsupported":
                job.checked.add(row["community_id"])
                job.revision += int(revision)
            if items:
                self._workers[source].submit(self._step, token, source)

    def status(self, token):
        with self._lock:
            job = self._live(token)
            if not job:
                return None
            job.touched = monotonic()
            return job.progress()

    def cancel(self, token):
        with self._lock:
            job = self._jobs.pop(token, None)
            if job:
                job.stop.set()

    def close(self):
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                job.stop.set()
            self._jobs.clear()
            for worker in self._workers.values():
                worker.shutdown(wait=False, cancel_futures=True)
