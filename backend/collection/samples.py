"""Revalidate immutable list pages, partition price units and annotate nearby public landmarks."""

import re
from collections import Counter
from hashlib import sha256
from statistics import median
from urllib.parse import urlsplit

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRegistry
from backend.app.db.rent_contract import local_day, parse_instant
from backend.app.services.geo import Point, distance_km
from backend.collection import linkage as ml
from backend.collection.client import clean, public_form
from backend.collection.entities import read
from backend.collection.plans import jobs
from backend.collection.resolution import trusted


def intake(city, scope, root, *, allow_empty=False):
    registry = SourceRegistry.load()
    cfg = CityConfigRegistry.load()[city]
    pages, events, attempts = [], {}, []
    for source in scope["sources"]:
        log = root / source / "attempts.json"
        if not log.exists():
            continue
        specs = {
            (
                p["district"],
                p["sources"][source]["requested_mode"],
                rooms,
                page,
                p["sources"][source].get("focus_label"),
            ): (p, directory)
            for p, directory, rooms, page in jobs(city, scope, source)
        }
        for meta in read(log):
            attempts.append(dict(source=source, **meta))
            if meta["status"] != "ok":
                continue
            d, mode, rooms, page = [meta[k] for k in ("district", "mode", "rooms", "page")]
            plan, directory = specs[d, mode, rooms, page, meta.get("label")]
            relative = f"{directory}/{source}-{rooms or 'all'}br-{page:03}.json"
            if meta["file"] != relative:
                raise ValueError("Changed page key")
            path = root / relative
            item = read(path)
            at = item["observed_at"]
            record = registry.require_local(source, local_day(parse_instant(at), cfg))
            spec = plan["sources"][source]
            url = spec["first" if page == 1 else "next"].format(rooms=rooms, page=page)
            form = public_form(spec, record.acquisition_url, d, rooms, page)
            if (
                item["source"] != source
                or url != item["url"]
                or item["search_form"] != form
                or urlsplit(url).netloc != urlsplit(record.acquisition_url).netloc
                or urlsplit(url).scheme != "https"
            ):
                raise ValueError("Changed source or search")
            if spec.get("project") and any(spec["project"] not in r["community_name"] for r in item["rows"]):
                raise ValueError("Unexpected project")
            digest = sha256(path.read_bytes()).hexdigest()
            m = item["metrics"]
            if len(item["rows"]) != m["accepted"] or sum(m.values()) != 2 * m["cards"]:
                raise ValueError("Unbalanced extraction")
            for r in item["rows"]:
                if (
                    r["source_id"] != source
                    or r["observed_at"] != at
                    or clean(r, plan, source, at, rooms) != r
                ):
                    raise ValueError("Mismatched list projection")
                key = ml.identity(r), at
                unit = scope["sources"][source][mode].get("pricing_unit", mode)
                if mode == "shared" and unit not in {"partial", "shared", "per_room"}:
                    raise ValueError("Invalid shared unit")
                event = dict(
                    r, family=record.family, digest=digest, pricing_unit=unit, target_label=meta.get("label")
                )
                if events.setdefault(key, event) != event:
                    raise ValueError("Conflicting duplicate time")
            pages.append(
                dict(
                    item,
                    source_district=d,
                    digest=digest,
                    page=page,
                    mode=mode,
                    rooms=rooms,
                    target_label=meta.get("label"),
                )
            )
    if not events and not allow_empty:
        raise ValueError("Empty trial")
    return pages, list(events.values()), attempts


def segment(row):
    if row["rental_type"] == "shared":
        return row.get("pricing_unit", "shared")
    if row["rental_type"] == "entire" and re.fullmatch(r"[1-9]\d*br", row["layout"]):
        return "entire_" + row["layout"]
    raise ValueError("Unknown price unit")


def enrich(row, previous):
    row["segment"] = segment(row)
    old = previous.get(ml.identity(row))
    row["new_id"] = int(old is None)
    if row["community_name"] in {row["district"], row["district"].removesuffix("区")}:
        row["reason"] = "missing_compound"
    elif old and old["rental_type"] != row["rental_type"]:
        row["reason"] = "changed_mode"
    elif row["product"] not in {"residential", "housing_candidate"}:
        row["reason"] = row["product"]
    elif row["rule"] in {"ambiguous", "conflict", "unresolved_zone"}:
        row["reason"] = row["rule"]
    else:
        row["reason"] = "eligible"


def nearby(rows, anchors, radius):
    """One entry per anchor and listing, but only one listing in the union."""
    hits = []
    cache = {}
    for r in rows:
        r.update(nearest=None, distance_m=None, near_work=0, near_campus=0)
        if not trusted(r):
            continue
        key = r["community_id"], r["lat"], r["lng"]
        if key not in cache:
            point = Point(lat=r["lat"], lng=r["lng"])
            cache[key] = sorted(
                ((1000 * distance_km(point, Point(lat=a["lat"], lng=a["lng"])), a) for a in anchors),
                key=lambda v: (v[0], v[1]["osm"]),
            )
        entries = cache[key]
        r["nearest"], r["distance_m"] = entries[0][1]["osm"], entries[0][0]
        for dist, a in entries:
            if dist > radius * 1000:
                break
            r["near_" + a["category"]] = 1
            hits.append(dict(listing=ml.identity(r), anchor=a["osm"], distance_m=round(dist, 2)))
    return hits


def resolved(rows):
    # Same mode, same layout, same community. No price or area conversion for a room.
    pairs, reps = [], []
    for group in ml.group(rows, "segment").values():
        local = ml.link(group)
        pairs.extend(local)
        reps.extend(ml.condense(group, local, "high"))
    return pairs, reps


def summary(rows):
    located = [r for r in rows if r["lat"] is not None]

    def groups(entries):
        return len({r["community_id"] for r in entries})

    candidates = [r for r in rows if r["reason"] == "eligible"]
    _, reps = resolved(candidates)
    by_cell = Counter((r["community_id"], r["segment"]) for r in reps if trusted(r))
    units = {r["segment"] for r in reps}
    prices = [r["monthly_rent"] for r in reps] if len(units) == 1 else []
    q = ml.quantiles(prices) if prices else [None] * 3
    return dict(
        ids=len(rows),
        new_ids=sum(r["new_id"] for r in rows),
        groups=groups(rows),
        positioned=groups(located),
        located=len(located),
        trusted=sum(trusted(r) for r in rows),
        pct=round(100 * len(located) / len(rows), 2) if rows else None,
        candidates=len(candidates),
        fresh_candidates=sum(r["new_id"] for r in candidates),
        representatives=len(reps),
        candidate_groups=groups(candidates),
        six_geo=sum(n >= 6 for n in by_cell.values()),
        p25=q[0],
        median=q[1],
        p75=q[2],
    )


def separate(rows):
    return {s: summary(items) for s, items in sorted(ml.group(rows, "segment").items())}


def focus(rows):
    return [r for r in rows if r["reason"] == "eligible" and (r["near_work"] or r["near_campus"])]


def rent_table(rows):
    result = []
    for s, sample in sorted(ml.group(rows, "segment").items()):
        for cid, cell in sorted(ml.group(sample, "community_id").items()):
            pairs, reps = resolved(cell)
            stats = ml.distribution(reps)
            r = reps[0]
            raw_mid = median(x["monthly_rent"] for x in cell)
            result.append(
                dict(
                    city=r["city"],
                    community_id=cid,
                    name=r["name"],
                    district=r["district"],
                    segment=s,
                    rental_type=r["rental_type"],
                    lat=r["lat"],
                    lng=r["lng"],
                    coordinate_source=r["coordinate_source"],
                    ids=len(cell),
                    id_median=raw_mid,
                    high_pairs=sum(p["status"] == "high" for p in pairs),
                    nearest=r["nearest"],
                    distance_m=round(r["distance_m"], 1),
                    start=min(x["observed_at"] for x in cell),
                    end=max(x["observed_at"] for x in cell),
                    reference_only=int(len(reps) < 6),
                    **stats,
                )
            )
    return result
