"""Price a commute shortlist without writing to the optimizer's versioned samples."""

import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from statistics import mean

from backend.app.db.rent_contract import local_day, parse_instant
from backend.collection import linkage as ml
from backend.collection import name_search as ns
from backend.collection.samples import resolved
from backend.scripts.wide_observations import screen_listings


def baseline(city, mode, groups):
    """Read eligible observations *before* deduplication, plus cross-group ID conflicts."""
    path = ns.ROOT_DIR / "baseline" / city / "research.db"
    if not groups or not path.is_file():
        return {}, set()
    wanted = {ml.identity(r) for pages in groups.values() for p in pages for r in p["rows"]}
    selected = defaultdict(list)
    blocked = set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for r in db.execute("""SELECT city,source_id,source_listing_id,community_id,rental_type,reason,
                family,listing_status,observed_at,layout,segment,pricing_unit,community_name,district,
                monthly_rent,area_sqm,coord_confidence,coordinate_source,product,rule FROM latest"""):
            if r["community_id"] in groups and r["rental_type"] == mode and r["reason"] == "eligible":
                selected[r["community_id"]].append(dict(r))
            elif ml.identity(r) in wanted:
                blocked.add(ml.identity(r))
    for cid, records in selected.items():
        for r in records:
            if ml.identity(r) in wanted and not any(
                ml.identity(n) == ml.identity(r) for page in groups[cid] for n in page["rows"]
            ):
                blocked.add(ml.identity(r))
    return selected, blocked


def rent(rows):
    return round(mean(r["monthly_rent"] for r in rows), 2) if rows else None


def reconcile(prior, current):
    """Compare observed fields only. Historical rows carry extra geocoding and review metadata."""
    keys = (
        "community_id",
        "rental_type",
        "pricing_unit",
        "layout",
        "area_sqm",
        "monthly_rent",
        "listing_status",
        "product",
    )
    events = {}
    conflicts = set()
    for r in prior + current:
        key = ml.identity(r), parse_instant(r["observed_at"])
        first = events.setdefault(key, r)
        if any(first[k] != r[k] for k in keys):
            conflicts.add(key[0])
    return [
        dict(r) for r in ml.latest([v for (key, _), v in events.items() if key not in conflicts])
    ], conflicts


def _distribution(cfg, reps):
    """Return only aggregate fields, using the same quantiles as the local rent table."""
    p25, median, p75 = ml.quantiles([r["monthly_rent"] for r in reps])
    areas = [r["area_sqm"] for r in reps if r["rental_type"] == "entire"]
    a25, a50, a75 = ml.quantiles(areas) if areas else (None, None, None)
    dates = [local_day(parse_instant(r["observed_at"]), cfg) for r in reps]
    return dict(
        p25=p25,
        median=median,
        p75=p75,
        area_p25=a25,
        area_median=a50,
        area_p75=a75,
        observed_from=str(min(dates)),
        observed_to=str(max(dates)),
        source_count=len({r["source_id"] for r in reps}),
        source_families=len({r["family"] for r in reps}),
    )


def compare(cfg, row, pages, old, blocked):
    """Re-screen once across old and new cards. Never add two aggregate means."""
    current = [r for p in pages for r in p["rows"] if ml.identity(r) not in blocked]
    # If a cache straddles a quarter, keep the most recent quarter only.
    last = max(local_day(parse_instant(p["at"]), cfg) for p in pages)
    current = [
        r
        for r in current
        if (last.year, (last.month - 1) // 3)
        == ((day := local_day(parse_instant(r["observed_at"]), cfg)).year, (day.month - 1) // 3)
    ]
    old_reps = resolved(old)[1]
    dates = [local_day(parse_instant(r["observed_at"]), cfg) for r in old + current]
    same_window = (
        bool(dates)
        and (max(dates) - min(dates)).days < 14
        and (min(dates).year, (min(dates).month - 1) // 3) == (max(dates).year, (max(dates).month - 1) // 3)
    )
    combine = same_window and len(old_reps) == row["baseline_n"] and rent(old_reps) == row["baseline_mean"]
    prior = old if combine else []
    previous = {ml.identity(r): r for r in prior}
    active, conflicts = reconcile(prior, current)
    modes = {ml.identity(r): {(r["rental_type"], r["pricing_unit"])} for r in active}
    screen_listings(active, previous, modes)
    valid = [r for r in active if r["reason"] == "eligible"]
    seen = {ml.identity(r) for r in current}
    hits = [r for r in valid if ml.identity(r) in seen]
    reps = resolved(valid)[1] if hits else []
    status = "merged" if reps and prior else "target" if reps else "empty"
    review = any(r["monthly_rent"] > 50000 or r["monthly_rent"] < 500 for r in reps)
    # A target-only quote may fill a gap, but cannot silently replace an unreproducible sample.
    # An independent newer period can stand on its own. Never mix old and new windows.
    base_day = date.fromisoformat(row["baseline_to"]) if row.get("baseline_to") else None
    first = min((local_day(parse_instant(r["observed_at"]), cfg) for r in hits), default=None)
    newer = bool(
        base_day
        and first
        and first > base_day
        and (
            (first - base_day).days >= 14
            or (base_day.year, (base_day.month - 1) // 3) != (first.year, (first.month - 1) // 3)
        )
    )
    usable = bool(reps) and not review and (combine or not row["baseline_n"] or newer)
    return dict(
        status=status,
        checked=[p["source"] for p in pages],
        matched_sources=sorted({r["source_id"] for r in hits}),
        checked_day=str(max(local_day(parse_instant(p["at"]), cfg) for p in pages)),
        cards=sum(p["count"] for p in pages),
        exact=sum(len(p["rows"]) for p in pages),
        conflicts=len(conflicts),
        hit_ids=len(hits),
        new_ids=sum(ml.identity(r) not in previous for r in hits) if combine else (None if hits else 0),
        needs_review=review,
        usable=usable,
        quoted_n=len(reps),
        quoted_mean=rent(reps),
        **(_distribution(cfg, reps) if reps else {}),
    )


def include_quotes(cfg, mode, items, *, groups=None):
    if groups is None:
        groups = ns.pages(cfg.city_id, mode, items)
    prior, blocked = baseline(cfg.city_id, mode, groups)
    owners = defaultdict(set)
    for cid, batch in groups.items():
        for page in batch:
            for r in page["rows"]:
                owners[ml.identity(r)].add(cid)
    blocked.update(key for key, cids in owners.items() if len(cids) > 1)
    for r in items:
        cid = r["community_id"]
        if cid in groups:
            r["lookup"] = compare(cfg, r, groups[cid], prior.get(cid, []), blocked)
        detail = r.get("lookup", {})
        r["mean"] = detail["quoted_mean"] if detail.get("usable") else r["baseline_mean"]
        r["n"] = detail["quoted_n"] if detail.get("usable") else r["baseline_n"]
    return items
