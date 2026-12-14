"""District-scoped entity resolution. Keep every source point, including conflicts."""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
from statistics import median

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.raw_store import normalize_name
from backend.app.services.geo import Coordinates, distance_km, to_wgs84
from backend.collection.client import BASE


def read(path):
    return json.loads(path.read_bytes())


def stable(city, district, name):
    return "community-" + sha256(f"{city}|{district}|{canonical(name)}".encode()).hexdigest()[:24]


def canonical(name):
    name = normalize_name(name)
    return re.sub(
        r"([一二三四五六七八九])(?=期)",
        lambda m: str("〇一二三四五六七八九".index(m[1])),
        name.replace("·", ""),
    )


def variants(raw, plan, zones):
    name = normalize_name(raw)
    yield name, "exact"
    base = [name]
    suffix = "(" + plan["district"].removesuffix("区") + ")"
    if name.endswith(suffix) and len(name) >= len(suffix) + 2:
        base.append(name[: -len(suffix)])
        yield base[-1], "district"
    for prefix in [plan["district"], *plan.get("prior_districts", [])]:
        if name.startswith(prefix) and len(name) >= len(prefix) + 2:
            rest = name[len(prefix) :]
            base.append(rest)
            yield rest, "district"
            for zone in zones:
                if rest.startswith(zone) and len(rest) - len(zone) >= 3:
                    base.append(rest[len(zone) :])
                    yield base[-1], "subdistrict"
                    break
    for label in base:
        if re.search(r"\d+号小区$", label):
            yield label[:-2], "numbered_compound"
        yield canonical(label), "normalized"
        # Generic suffixes are removable. Never truncate street numbers, phases or directions.
        short = re.sub("(小区|住宅)$", "", canonical(label))
        if len(short) >= 2:
            for suffix in ("", "小区", "住宅"):
                if short + suffix != canonical(label):
                    yield short + suffix, "generic_suffix"


def load_points(plan):
    cfg = CityConfigRegistry.load()[plan["city"]]
    points = []
    for spec in plan["catalogs"]:
        path = BASE / spec["path"]
        if spec.get("optional") and not path.exists():
            continue
        for entry in read(path):
            if entry["district"] != plan["district"] or entry.get("city", cfg.city_id) != cfg.city_id:
                continue
            point = to_wgs84(Coordinates(lat=entry["lat"], lng=entry["lng"]), entry["coord_type"])
            if not cfg.contains_point(point):
                continue
            label = spec["source"] if spec["source"] != "extra" else entry["source"]
            points.append(
                dict(
                    entry,
                    city=cfg.city_id,
                    source=label,
                    point=point,
                    source_url=entry.get("source_url") or spec.get("url"),
                    license=entry.get("license") or spec.get("license"),
                )
            )
    return points


def index_points(points):
    index = defaultdict(dict)
    for point in points:
        for value in (point["name"], *(point.get("aliases") or [])):
            for name in {normalize_name(value), canonical(value)}:
                index[name][point["source"], point["community_id"]] = point
    return index


def separation(a, b):
    return round(distance_km(a["point"], b["point"]) * 1000, 1)


def resolve(names, plan, points, reviewed, limit=200):
    index = index_points(points)
    zones = sorted(
        set(plan.get("zones", [])) | {p["subdistrict"] for p in points if p.get("subdistrict")},
        key=lambda x: (-len(x), x),
    )
    assignments, entities, evidence, conflicts = {}, {}, {}, {}
    for raw in sorted(names):
        choices = list(variants(raw, plan, zones))
        if raw in reviewed and reviewed[raw].get("links"):
            choices.insert(0, (normalize_name(reviewed[raw]["name"]), "reviewed_alias"))
        issue = "no_candidate"
        for label, rule in choices:
            matches = list(index.get(label, {}).values())
            if not matches:
                continue
            if rule == "reviewed_alias" and reviewed[raw]["id"] not in {m["community_id"] for m in matches}:
                continue
            if rule == "reviewed_alias":
                known = {x["community_id"] for x in matches}
                matches.extend(
                    m for m in index.get(normalize_name(raw), {}).values() if m["community_id"] not in known
                )
            # Different IDs from the same directory are not interchangeable.
            repeated = any(n > 1 for n in Counter(p["source"] for p in matches).values())
            spread = max((separation(a, b) for a, b in combinations(matches, 2)), default=0)
            if repeated or spread > limit:
                issue = "ambiguous" if repeated else "conflict"
                # Seek a third independent vote, including a generic suffix equivalent.
                # Require a unique agreeing pair and an isolated outlier. A chain is insufficient.
                pool = list(matches)
                if len(pool) == 2 and not repeated:
                    for alternate, kind in choices:
                        if kind == "generic_suffix":
                            for candidate in index.get(alternate, {}).values():
                                if candidate["source"] not in {p["source"] for p in pool}:
                                    pool.append(candidate)
                conflicts[raw] = dict(
                    reason=issue, metres=spread, candidates=[m["community_id"] for m in pool]
                )
                if len(pool) != 3 or len({p["source"].split("_")[0] for p in pool}) != 3:
                    break
                near = [(a, b) for a, b in combinations(pool, 2) if separation(a, b) <= limit]
                if len(near) != 1:
                    break
                matches = list(near[0])
                conflicts[raw]["supported"] = [m["community_id"] for m in matches]
                rule = "two_of_three"
            chosen = matches[0]
            cid = stable(plan["city"], plan["district"], chosen["name"])
            # Alias collisions between separate source records must not create a synthetic join.
            if cid in entities and entities[cid]["origin"] != chosen["community_id"]:
                issue = "ambiguous"
                break
            families = {m["source"].split("_")[0] for m in matches}
            strength = "corroborated" if len(families) > 1 else "single"
            if rule in {"generic_suffix", "normalized", "subdistrict"} and len(families) < 2:
                strength = "tentative"
            e = entities.setdefault(
                cid,
                dict(
                    community_id=cid,
                    city=plan["city"],
                    district=plan["district"],
                    name=chosen["name"],
                    origin=chosen["community_id"],
                    coordinate_source=chosen["source"],
                    lat=chosen["point"].lat,
                    lng=chosen["point"].lng,
                    coord_type="wgs84",
                ),
            )
            for m in matches:
                evidence[cid, m["source"], m["community_id"]] = dict(
                    community_id=cid,
                    origin=m["community_id"],
                    name=m["name"],
                    source=m["source"],
                    source_id=str(m.get("source_id") or m["community_id"]),
                    source_url=m["source_url"],
                    license=m["license"],
                    retrieved_at=m.get("retrieved_at"),
                    original_lat=m["lat"],
                    original_lng=m["lng"],
                    original_crs=m["coord_type"],
                    lat=m["point"].lat,
                    lng=m["point"].lng,
                    offset_m=separation(chosen, m),
                )
            assignments[raw] = dict(e, rule=rule, coord_confidence=strength)
            break
        if raw not in assignments:
            cid = stable(plan["city"], plan["district"], raw).replace("community-", "pending-")
            e = entities.setdefault(
                cid,
                dict(
                    community_id=cid,
                    city=plan["city"],
                    district=plan["district"],
                    name=raw,
                    origin=None,
                    coordinate_source=None,
                    lat=None,
                    lng=None,
                    coord_type=None,
                ),
            )
            assignments[raw] = dict(e, rule=issue, coord_confidence="none")
    return assignments, entities, list(evidence.values()), conflicts


def audit(points, names, limit):
    # One comparison per normalized unique name and source pair, before conflict rejection.
    idx = index_points(points)
    offsets = defaultdict(list)
    for name in {normalize_name(n) for n in names}:
        rows = list(idx.get(name, {}).values())
        counts = Counter(r["source"] for r in rows)
        for a, b in combinations(rows, 2):
            if counts[a["source"]] == counts[b["source"]] == 1:
                offsets["/".join(sorted([a["source"], b["source"]]))].append(separation(a, b))
    return {
        k: dict(pairs=len(v), within=sum(d <= limit for d in v), median=round(median(v), 1), max=max(v))
        for k, v in offsets.items()
    }


def blind_osm(names, plan, points, limit):
    """Exclude OSM points and hand-reviewed aliases from the proposed matches."""
    reference = index_points([p for p in points if p["source"].startswith("osm")])
    predictions = resolve(names, plan, [p for p in points if not p["source"].startswith("osm")], {}, limit)[0]
    by_site = {}
    for raw, choice in predictions.items():
        truth = list(reference.get(normalize_name(raw), {}).values())
        if len(truth) != 1 or choice["lat"] is None:
            continue
        target = truth[0]
        estimate = Coordinates(lat=choice["lat"], lng=choice["lng"])
        # Deduplicate aliases of one reference site.
        by_site[target["community_id"]] = round(distance_km(estimate, target["point"]) * 1000, 1)
    distances = list(by_site.values())
    return dict(
        sites=len(distances),
        within=sum(d <= limit for d in distances),
        median_m=round(median(distances), 1) if distances else None,
        max_m=max(distances, default=None),
    )


def coverage(rows, plan, points, reviewed, limit, assignments):
    names = [r["community_name"] for r in rows]

    def stage(pool):
        mapping = resolve(names, plan, pool, reviewed, limit)[0]
        return sum(mapping[n]["lat"] is not None for n in names)

    matched = [assignments[n] for n in names if assignments[n]["lat"] is not None]
    return dict(
        rows=len(rows),
        blind_osm=blind_osm(set(names), plan, points, limit),
        osm=stage([p for p in points if p["source"].startswith("osm")]),
        legacy_plus_names=stage([p for p in points if p["source"] in ("osm", "osm_extra", "lj2019")]),
        matched=len(matched),
        strength=dict(Counter(m["coord_confidence"] for m in matched)),
        sources=dict(Counter(m["coordinate_source"] for m in matched)),
        matched_labels=len({n for n in names if assignments[n]["lat"] is not None}),
        labels=len(set(names)),
        comparison=audit(points, names, limit),
    )
