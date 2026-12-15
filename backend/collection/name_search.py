"""Rate-limited research lists. Cache by public community, never by a user's trip."""

import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache, partial

import requests
import yaml

from backend.app.config.source_registry import SourceRegistry
from backend.app.db.raw_store import ROOT
from backend.app.db.rent_contract import timestamp, local_day, parse_instant
from backend.collection.adapters import fang_name, house365_name, municipal_name, shanghai_name
from backend.collection.client import BASE, clean
from backend.collection.targeting import public_name, name_key

ROOT_DIR = BASE / "target"
FETCHERS = {
    "fang_name": fang_name.fetch,
    "municipal_name": municipal_name.fetch,
    "house365_name": house365_name.fetch,
    "shanghai_name": shanghai_name.fetch,
    "shanghai_room_name": partial(shanghai_name.fetch, mode="shared"),
}


@lru_cache(maxsize=1)
def settings():
    return yaml.safe_load((ROOT / "config/collection/target_lookup.yaml").read_text(encoding="utf-8"))


def sources(city, mode):
    return settings().get(city, {}).get(mode, {})


def project(cfg, mode, row, source, cards, at):
    spec = sources(cfg.city_id, mode)[source]
    record = SourceRegistry.load().require_local(source, local_day(parse_instant(at), cfg))
    plan = dict(
        city=cfg.city_id,
        city_label=cfg.display_name,
        district=row["district"],
        sources={source: dict(spec, requested_mode=mode)},
    )
    rows = []
    for raw in cards:
        try:
            card = clean(raw, plan, source, at)
        except ValueError:
            continue
        if name_key(card["community_name"]) != name_key(row["name"]):
            continue
        card.update(
            community_id=row["community_id"],
            family=record.family,
            pricing_unit="per_room" if mode == "shared" else mode,
            rule="exact_public_name",
            coordinate_source="demo_directory",
            coord_confidence="single",
        )
        rows.append(card)
    return dict(source=source, at=at, count=len(cards), rows=rows)


def connect():
    ROOT_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ROOT_DIR / "lists.sqlite", timeout=30)
    db.execute("""CREATE TABLE IF NOT EXISTS lists (
        city TEXT, mode TEXT, cid TEXT, district TEXT, name TEXT, source TEXT, at REAL, data TEXT,
        PRIMARY KEY(city,mode,cid,district,name,source))""")
    db.execute("CREATE TABLE IF NOT EXISTS throttle(source TEXT PRIMARY KEY, available REAL)")
    return db


def scope(city, mode, row):
    return (city, mode, row["community_id"], row["district"], row["name"])


def save_page(db, city, mode, row, page):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO lists VALUES(?,?,?,?,?,?,?,?)",
            (
                *scope(city, mode, row),
                page["source"],
                parse_instant(page["at"]).timestamp(),
                json.dumps(page, ensure_ascii=False),
            ),
        )


def pages(city, mode, items):
    if not (ROOT_DIR / "lists.sqlite").is_file():
        return {}
    known = {scope(city, mode, r) for r in items if r["searchable"]}
    result = {}
    if not known:
        return result
    with closing(connect()) as db:
        query = (
            "SELECT cid,district,name,source,data FROM lists WHERE city=? AND mode=? AND at BETWEEN ? AND ?"
        )
        params = [city, mode, time.time() - 86400, time.time()]
        if len(known) == 1:
            query += " AND cid=?"
            params.append(next(iter(known))[2])
        for cid, district, name, source, data in db.execute(query, params):
            if (city, mode, cid, district, name) in known and source in sources(city, mode):
                result.setdefault(cid, []).append(json.loads(data))
    return result


def lookup(cfg, mode, row, source, *, wait=False, background=False):
    """One public list. A failed source pauses independently. No login or redirect handling."""
    city = cfg.city_id
    spec = sources(city, mode)[source]
    if not row["searchable"] or not public_name(row["name"]):
        return "unsupported"
    with closing(connect()) as db:
        waiting_until = time.monotonic() + 65
        while True:
            with db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                # A background run may have filled this gap during the foreground queue wait.
                if (
                    wait
                    and not background
                    and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='community_prices'"
                    ).fetchone()
                    and db.execute(
                        """SELECT 1 FROM community_prices WHERE city=? AND mode=? AND cid=?
                        AND district=? AND name=? AND mean_rent IS NOT NULL""",
                        scope(city, mode, row),
                    ).fetchone()
                ):
                    return "priced"
                hit = db.execute(
                    """SELECT at FROM lists WHERE city=? AND mode=? AND cid=?
                                AND district=? AND name=? AND source=?""",
                    (*scope(city, mode, row), source),
                ).fetchone()
                if hit and 0 <= now - hit[0] < 86400:
                    return "cached"
                gate = db.execute("SELECT available FROM throttle WHERE source=?", (source,)).fetchone()
                delay = gate[0] - now if gate else 0
                if delay <= 0:
                    db.execute("INSERT OR REPLACE INTO throttle VALUES(?,?)", (source, now + 90))
                    break
            if not wait or delay > 90 or time.monotonic() >= waiting_until:
                return "busy"
            # A second process may be fetching for this host. Respect its lease and
            # recheck after it commits, including a possible cache hit for the same home.
            if delay > spec["seconds"] + 1:
                time.sleep(0.6)
            else:
                time.sleep(delay + (0.5 if background else 0))
        status = "failed"
        try:
            with requests.Session() as session:
                session.trust_env = False
                cards = FETCHERS[spec["adapter"]](session, row["district"], row["name"])
            page = project(cfg, mode, row, source, cards, timestamp(datetime.now(timezone.utc)))
            save_page(db, city, mode, row, page)
            status = "done"
        except (requests.RequestException, ValueError) as exc:
            if str(exc) in {
                "FANG_INVALID_SCOPE",
                "HOUSE365_INVALID_NAME",
                "HOUSE365_INVALID_SCOPE",
                "njzl: invalid district or page",
                "njzl: invalid search name",
            }:
                status = "unsupported"
            else:
                # No request URLs, response text or trip information in logs.
                code = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    and str(exc).replace("_", "").isalnum()
                    and str(exc).isascii()
                    and len(str(exc)) < 60
                    else type(exc).__name__
                )
                logging.getLogger(__name__).warning("Paused %s after %s", source, code)
        finally:
            cooldown = 3600 if status == "failed" else max(3, spec["seconds"])
            with db:
                db.execute("UPDATE throttle SET available=? WHERE source=?", (time.time() + cooldown, source))
        return status
