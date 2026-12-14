"""Resolve place names within a district without conflating phases or market zones."""

import re
from collections import Counter, defaultdict
from itertools import combinations

from backend.app.db.raw_store import normalize_name
from backend.collection import entities as me
from backend.collection.client import BASE

NUMBER = "零一二三四五六七八九"
ORDER = re.compile(
    r"第?([一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九]|[1-9]\d?)(?=街区|期|组团|区$)"
)


def section(label):
    def replace(m):
        value = m.group(1)
        if value.isdigit():
            return value
        if "十" in value:
            a, b = value.split("十")
            return str(10 * NUMBER.index(a or "一") + NUMBER.index(b or "零"))
        return str(NUMBER.index(value))

    s = re.sub(
        r"\((第?[一二三四五六七八九十0-9]+(?:期|组团|街区)|[东西南北]区)\)$", r"\1", normalize_name(label)
    )
    return re.sub(r"(?<=园)([一二三四五六七八九])(?=园$)", replace, ORDER.sub(replace, s))


def section_aliases(points):
    return [dict(p, aliases=sorted(set(p.get("aliases") or []) | {section(p["name"])})) for p in points]


def consensus(pool, limit):
    # Split geometries in one catalog are not extra votes. Require every pair within
    # range and two other families, so neither a chain nor distant names can pass.
    families = {p["source"].split("_")[0] for p in pool}
    if len(families) < 3 or len(pool) == len(families):
        return []
    if any(me.separation(a, b) > limit for a, b in combinations(pool, 2)):
        return []
    return pool


def assign(names, plan, points, reviewed, limit):
    # Resolve the normalized name only after retaining the section number and direction.
    key = {name: section(name) if name not in reviewed else name for name in names}
    pool = section_aliases(points)
    found, entities, evidence, issues = me.resolve(set(key.values()), plan, pool, reviewed, limit)
    if issues:
        index = me.index_points(pool)
        for name, issue in issues.items():
            if issue["reason"] != "ambiguous":
                continue
            choices = list(index.get(normalize_name(name), {}).values())
            group = consensus(choices, limit)
            if not group:
                continue
            repeated = {s for s, n in Counter(p["source"] for p in group).items() if n > 1}
            unique = [p for p in group if p["source"] not in repeated]
            if len({p["source"].split("_")[0] for p in unique}) < 2:
                continue
            mapping, other, proof, _ = me.resolve([name], plan, unique, {}, limit)
            item = mapping[name]
            cid = item["community_id"]
            if item["coord_confidence"] != "corroborated":
                continue
            if cid in entities and entities[cid]["origin"] != item["origin"]:
                continue
            found[name] = dict(item, rule="consistent_multi_polygon")
            entities.update(other)
            issue["supported"] = [p["community_id"] for p in unique]
            known = {(p["community_id"], p["source"], p["origin"]) for p in evidence}
            evidence.extend(p for p in proof if (p["community_id"], p["source"], p["origin"]) not in known)
    result = {}
    for name, label in key.items():
        item = found[label]
        if label != normalize_name(name) and item["coordinate_source"] and item["rule"] == "exact":
            item = dict(item, rule="section_number")
        result[name] = item
    return result, entities, evidence, {n: issues[k] for n, k in key.items() if k in issues}


def choose_zone(candidates, raw, plan, zone):
    # A market tag can cover multiple administrative districts. Abstain on any collision.
    candidates = [c for c in candidates if c["rule"] not in {"no_candidate"}]
    if len(candidates) == 1 and candidates[0]["coord_confidence"] in {"single", "corroborated"}:
        return candidates[0]
    reason = "ambiguous" if candidates else "unresolved_zone"
    item = dict(
        city=plan["city"],
        district=zone,
        name=raw,
        origin=None,
        coordinate_source=None,
        community_id=me.stable(plan["city"], zone, raw).replace("community-", "pending-"),
        lat=None,
        lng=None,
        coord_type=None,
        rule=reason,
        coord_confidence="none",
    )
    return item


def key(row):
    return row["source_district"], row["community_name"]


def resolve_city(history, plan, limit):
    by_area = defaultdict(set)
    for r in history:
        by_area[r["district"]].add(r["community_name"])
    zones = plan.get("zones", {})
    lookup, entities, support, problems = {}, {}, [], []
    for district in plan["districts"]:
        if district in zones:
            continue
        opts = plan.get("district_options", {}).get(district, {})
        scoped = dict(city=plan["city"], district=district, catalogs=plan["catalogs"], **opts)
        names = set(by_area[district])
        for zone, choices in zones.items():
            if district in choices:
                names.update(by_area[zone])
        if not names:
            continue
        points = me.load_points(scoped)
        reviewed = {}
        for path in opts.get("reviewed", []):
            reviewed.update(me.read(BASE / path))
        reviewed.update(opts.get("aliases", {}))
        result, places, evidence, issues = assign(names, scoped, points, reviewed, limit)
        lookup.update({(district, name): item for name, item in result.items()})
        entities.update(places)
        support.extend(evidence)
        problems.extend(dict(district=district, label=k, **v) for k, v in issues.items())

    for zone, choices in zones.items():
        for name in by_area[zone]:
            item = choose_zone([lookup[d, name] for d in choices], name, plan, zone)
            lookup[zone, name] = item
            entities.setdefault(
                item["community_id"], {k: v for k, v in item.items() if k not in ("rule", "coord_confidence")}
            )

    keys = {(r["district"], r["community_name"]) for r in history}
    mapping = {k: lookup[k] for k in keys}
    used = {v["community_id"] for v in mapping.values()}
    return dict(
        mapping=mapping,
        entities=[v for k, v in entities.items() if k in used],
        evidence=[p for p in support if p["community_id"] in used],
        conflicts=problems,
    )


def trusted(row):
    return row["coord_confidence"] in {"single", "corroborated"}
