"""Materialized community means, including explicit gaps, for local research only."""

import json
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone, date

from backend.app.db.rent_contract import local_day
from backend.collection import name_search as ns
from backend.collection.target_quotes import include_quotes
from backend.collection.targeting import name_key, public_name

REFRESH_DAYS = 7
KEEP_DAYS = 14


def open_inventory():
    from backend.app.demo_data import DemoCatalog

    return DemoCatalog().cities


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS community_prices(
        city TEXT, mode TEXT, cid TEXT, district TEXT, name TEXT, searchable INTEGER,
        mean_rent REAL, n INTEGER, observed_from TEXT, observed_to TEXT,
        origin TEXT, checked TEXT, quote TEXT, PRIMARY KEY(city,mode,cid),
        CHECK ((mean_rent IS NULL AND n=0) OR (mean_rent>0 AND n>0))) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS price_state(
        city TEXT,mode TEXT,signature TEXT, PRIMARY KEY(city,mode))""")
    # Both workers and user lookups write to lists. Empty pages invalidate the check history too.
    for event, ref in [("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE", "NEW")]:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS prices_after_{event} AFTER {event} ON lists
            BEGIN DELETE FROM price_state WHERE city={ref}.city AND mode={ref}.mode; END""")


def _read(db, city, mode):
    result = []
    for cid, district, name, searchable, mean, n, start, end, origin, checked, quote in db.execute(
        """SELECT cid,district,name,searchable,mean_rent,n,observed_from,observed_to,
                  origin,checked,quote FROM community_prices WHERE city=? AND mode=?""",
        (city, mode),
    ):
        result.append(
            dict(
                community_id=cid,
                district=district,
                name=name,
                searchable=bool(searchable),
                mean=mean,
                n=n,
                observed_from=start,
                observed_to=end,
                origin=origin,
                checked=json.loads(checked),
                lookup=json.loads(quote) if quote else None,
            )
        )
    return result


def _catalog(homes, prices):
    counts = Counter((h.district, name_key(h.name)) for h in homes.values())
    for cid, h in homes.items():
        base = prices.get(cid)
        yield dict(
            community_id=cid,
            name=h.name,
            district=h.district,
            searchable=public_name(h.name) and counts[h.district, name_key(h.name)] == 1,
            baseline_n=base.independent_sample_count if base else 0,
            baseline_mean=base.rent if base else None,
            baseline_to=str(base.observed_to) if base else None,
        )


def _build(db, city, mode, homes, now, today):
    key = city.cfg.city_id
    prices = city.mean_groups.get(("any", mode, "listing"), {})
    items = {r["community_id"]: r for r in _catalog(homes, prices)}
    past = {r["community_id"]: r for r in _read(db, key, mode)}
    checked = defaultdict(dict)
    groups = defaultdict(list)
    enabled = ns.sources(key, mode)
    for cid, district, name, source, at, data in db.execute(
        "SELECT cid,district,name,source,at,data FROM lists WHERE city=? AND mode=? AND at<=?",
        (key, mode, now),
    ):
        r = items.get(cid)
        if (
            not r
            or source not in enabled
            or not r["searchable"]
            or (r["district"], r["name"]) != (district, name)
        ):
            continue
        checked[cid][source] = at
        if now - at < REFRESH_DAYS * 86400:
            groups[cid].append(json.loads(data))
    include_quotes(city.cfg, mode, list(items.values()), groups=groups)
    for cid, r in items.items():
        base = prices.get(cid)
        q = r.get("lookup")
        prior = past.get(cid)
        origin = "baseline" if base else "empty" if checked[cid] else "missing"
        # An empty or unavailable page is not evidence of a withdrawal. Retain the actual date.
        if (
            not (q and q["usable"])
            and r["searchable"]
            and prior
            and prior["origin"] in {"lookup", "retained"}
            and (prior["name"], prior["district"]) == (r["name"], r["district"])
            and (not base or prior["observed_to"] > str(base.observed_to))
            and 0 <= (today - date.fromisoformat(prior["observed_to"])).days < KEEP_DAYS
            and (not q or not q["exact"])
        ):
            q = dict(prior["lookup"], retained=True)
            origin = "retained"
        if q and q["usable"]:
            mean, n, start, end = q["quoted_mean"], q["quoted_n"], q["observed_from"], q["observed_to"]
            if origin != "retained":
                origin = "lookup"
        else:
            mean, n = r["baseline_mean"], r["baseline_n"]
            start = str(base.observed_from) if base else None
            end = r["baseline_to"]
        yield (
            key,
            mode,
            cid,
            r["district"],
            r["name"],
            int(r["searchable"]),
            mean,
            n,
            start,
            end,
            origin,
            json.dumps(checked[cid], sort_keys=True),
            json.dumps(q, sort_keys=True) if q else None,
        )


def sync(city, mode):
    """Read the indexed product; atomically rebuild when lists, base files or local date changed."""
    key = city.cfg.city_id
    now = ns.time.time()
    today = local_day(datetime.fromtimestamp(now, timezone.utc), city.cfg)
    from backend.app.demo_data import residential_directory

    homes = residential_directory(city)
    audit = ns.ROOT_DIR / "baseline" / key / "research.db"
    audit_stamp = audit.stat().st_mtime_ns if audit.is_file() else None
    signature = json.dumps(
        [city.rent_version, len(homes), audit_stamp, str(today), ns.sources(key, mode)], sort_keys=True
    )
    with closing(ns.connect()) as db, db:
        _schema(db)

        def valid():
            return db.execute(
                "SELECT signature FROM price_state WHERE city=? AND mode=?", (key, mode)
            ).fetchone() == (signature,)

        if not valid():
            db.execute("BEGIN IMMEDIATE")
            if not valid():
                rows = list(_build(db, city, mode, homes, ns.time.time(), today))
                db.execute("DELETE FROM community_prices WHERE city=? AND mode=?", (key, mode))
                db.executemany("INSERT INTO community_prices VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                db.execute("INSERT OR REPLACE INTO price_state VALUES(?,?,?)", (key, mode, signature))
                db.commit()
        return _read(db, key, mode)
