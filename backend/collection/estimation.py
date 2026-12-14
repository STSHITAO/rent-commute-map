"""Spatial, product-specific asking rent estimates. Evaluation always precedes full refitting."""

from collections import Counter, defaultdict
from hashlib import sha256
from statistics import median

import numpy as np
from scipy.spatial import cKDTree

from backend.app.services.geo import Point, distances_km
from backend.collection import linkage as ml


def split_key(value):
    return sha256(("wide-v1|" + value).encode()).digest()


def held_out(cid):
    return int.from_bytes(split_key(cid)[:8], "big") % 5 == 0


def product(segment):
    return "entire" if segment.startswith("entire_") else "shared"


def point(row):
    return Point(lat=row["lat"], lng=row["lng"])


def aggregate(entries):
    price = ml.quantiles([r["monthly_rent"] for r in entries])
    area = ml.quantiles([r["area_sqm"] for r in entries])
    dates = sorted(r["observed_at"] for r in entries)
    return dict(
        n=len(entries),
        median=price[1],
        p25=price[0],
        p75=price[2],
        area_p25=area[0],
        area_median=area[1],
        area_p75=area[2],
        start=dates[0],
        end=dates[-1],
        source_count=len({r["source_id"] for r in entries}),
        families=len({r["family"] for r in entries}),
    )


def cell(place, segment, entries):
    fields = "city community_id name district lat lng coordinate_source".split()
    base = {k: place[k] for k in fields}
    return dict(**base, segment=segment, rental_type=product(segment), **aggregate(entries))


def position(p):
    lat, lng = np.radians([p.lat, p.lng])
    return (np.cos(lat) * np.cos(lng), np.cos(lat) * np.sin(lng), np.sin(lat))


class Market:
    """One vote per compound, same district and price unit. Never use the target as a neighbor."""

    def __init__(self, cells):
        buckets = defaultdict(list)
        for c in cells:
            buckets[c["city"], c["district"], c["segment"]].append(c)
        self.indices = {}
        for key, rows in buckets.items():
            tree = cKDTree([position(point(r)) for r in rows])
            self.indices[key] = tree, rows, median(r["median"] for r in rows)

    def predict(self, place, segment):
        index = self.indices.get((place["city"], place["district"], segment))
        if not index:
            return None
        tree, rows, baseline = index
        home = point(place)
        # Exact spherical ordering, then verify distances in the application's WGS84 metric.
        ids = np.atleast_1d(tree.query(position(home), k=min(len(rows), 11))[1])
        nearby = [rows[i] for i in ids if rows[i]["community_id"] != place["community_id"]][:10]
        if len(nearby) < 4:
            return None
        km = distances_km(home, [point(c) for c in nearby])
        nearby = [r for r, d in zip(nearby, km) if d <= 5]
        n = sum(r["n"] for r in nearby)
        if len(nearby) < 4 or n < 6:
            return None
        q1, mid, q3 = ml.quantiles([c["median"] for c in nearby])
        return dict(
            local=mid,
            local_p25=q1,
            local_p75=q3,
            neighbors=len(nearby),
            support_n=n,
            local_area=median(c["area_median"] for c in nearby),
            max_distance_m=round(1000 * km[len(nearby) - 1]),
            district_median=baseline,
            start=min(c["start"] for c in nearby),
            end=max(c["end"] for c in nearby),
            ids=[r["community_id"] for r in nearby],
        )


def estimate(raw, neighborhood, mode):
    if not raw:
        return neighborhood["local"], "area_reference"
    if raw["n"] >= 3:
        return raw["median"], "observed"
    if neighborhood is None:
        return raw["median"], "thin_observed"
    local = neighborhood["local"]
    if mode == "entire":
        ratio = raw["area_median"] / neighborhood["local_area"]
        local *= min(1.2, max(0.8, ratio**0.5))
    own = raw["n"] / (raw["n"] + 1)
    return round(raw["median"] * own + local * (1 - own), 2), "shrunk"


def price_row(place, segment, raw, market):
    around = None
    if raw is None or raw["n"] < 3:
        around = market.predict(place, segment)
    if not raw and not around:
        return None
    rent, method = estimate(raw, around, product(segment))
    if raw:
        result = dict(raw)
    else:
        fields = "city community_id name district lat lng coordinate_source".split()
        result = {k: place[k] for k in fields}
        result.update(
            segment=segment,
            rental_type=product(segment),
            n=0,
            median=None,
            p25=None,
            p75=None,
            area_p25=None,
            area_median=None,
            area_p75=None,
            start=around["start"],
            end=around["end"],
            source_count=0,
            families=0,
        )
    result.update(model_rent=rent, method=method)
    for field in ("neighbors", "support_n", "max_distance_m", "local_p25", "local_p75"):
        result[field] = (around or {}).get(field)
    return result


def metrics(rows):
    valid = [r for r in rows if r["prediction"] is not None]
    result = dict(attempted=len(rows), predicted=len(valid))
    if not valid:
        return result
    for field in ("baseline", "prediction"):
        err = np.array([abs(r[field] - r["truth"]) for r in valid])
        ape = 100 * err / [r["truth"] for r in valid]
        result[field] = dict(
            mdape=round(float(np.median(ape)), 2),
            within20=round(float(np.mean(ape <= 20) * 100), 2),
            mae=round(float(np.mean(err)), 1),
            p90=round(float(np.percentile(ape, 90)), 2),
        )
    return result


def linked_to(keys, edges):
    # Even uncertain edges exclude a pair from opposite sides of the low-n exercise.
    found = set(keys)
    stack = list(found)
    while stack:
        for other in edges.get(stack.pop(), ()):
            if other not in found:
                stack.append(other)
                found.add(other)
    return found


def evaluate(groups, cells, edges):
    market = Market(c for (cid, _), c in cells.items() if not held_out(cid))
    results, skipped = [], Counter()
    for key, raw in cells.items():
        cid, seg = key
        if not held_out(cid):
            continue
        mode = product(seg)
        local = market.predict(raw, seg)
        assert not local or all(not held_out(v) for v in local["ids"])

        def record(task, k, n, truth, base, predicted):
            results.append(
                dict(
                    community_id=cid,
                    segment=seg,
                    rental_type=mode,
                    task=task,
                    k=k,
                    test_n=n,
                    truth=truth,
                    baseline=base,
                    prediction=predicted,
                    neighbors=(local or {}).get("ids", []),
                )
            )

        record(
            "zero",
            0,
            raw["n"],
            raw["median"],
            (local or {}).get("district_median"),
            (local or {}).get("local"),
        )
        if raw["n"] < 2:
            continue
        ordered = sorted(groups[key], key=lambda r: split_key(ml.identity(r)))
        k = 1 if len(ordered) <= 3 else 2
        support = ordered[:k]
        related = linked_to([ml.identity(r) for r in support], edges)
        test = [r for r in ordered[k:] if ml.identity(r) not in related]
        if not test:
            skipped[mode] += 1
            continue
        few = aggregate(support)
        record(
            "low",
            k,
            len(test),
            median(r["monthly_rent"] for r in test),
            few["median"],
            estimate(few, local, mode)[0] if local else None,
        )
    summary = dict(
        holdout_communities=len({r["community_id"] for r in results}), skipped_possible_duplicates=skipped
    )
    for task in ("low", "zero"):
        subset = [r for r in results if r["task"] == task]
        summary[task] = {
            m: metrics([r for r in subset if m == "all" or r["rental_type"] == m])
            for m in ("all", "entire", "shared")
        }
        if task == "low":
            for k in (1, 2):
                summary[task][f"n{k}"] = metrics([r for r in subset if r["k"] == k])
        else:
            summary[task]["test_n3_or_more"] = metrics([r for r in subset if r["test_n"] >= 3])
    return summary, results
