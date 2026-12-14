"""Train-only robust size adjustment and neighborhood shrinkage for sparse rental cells."""

from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
from math import exp, log
from statistics import mean, median

import numpy as np

from backend.app.services.geo import Point, distances_km
from backend.collection import linkage as ml
from backend.collection.resolution import trusted


def area_overlap(a, b):
    return abs(a - b) <= max(2, 0.05 * min(a, b))


def priority(row):
    return sha256(ml.identity(row).encode()).digest()


def cell(r):
    return r["community_id"], r["layout"]


def eligible_for_test(targets, train):
    # Size-only exclusion is deliberately independent of the external price.
    pool = ml.blocks(train)
    chosen = defaultdict(list)
    for r in sorted(targets, key=priority):
        k = cell(r)
        if not trusted(r):
            yield r, "unverified_location"
        elif any(area_overlap(r["area_sqm"], v["area_sqm"]) for v in pool.get(k, ())):
            yield r, "train_area_overlap"
        elif any(area_overlap(r["area_sqm"], a) for a in chosen[k]):
            yield r, "test_area_overlap"
        else:
            chosen[k].append(r["area_sqm"])
            yield r, "independent"


def elasticity(rows):
    # Robust within-community log slopes, one vote per cell. No cross-district price levels.
    values = defaultdict(list)
    for (_, layout), group in ml.blocks(rows).items():
        slopes = []
        for a, b in combinations(group, 2):
            da = log(a["area_sqm"] / b["area_sqm"])
            if abs(da) >= log(1.15):
                slopes.append(log(a["monthly_rent"] / b["monthly_rent"]) / da)
        if slopes:
            values[layout].append(median(slopes))
    result = {}
    for layout in sorted({r["layout"] for r in rows}):
        xs = values[layout]
        beta = (len(xs) * median(xs) + 10 * 0.5) / (len(xs) + 10) if xs else 0.5
        result[layout] = dict(cells=len(xs), slope=round(min(0.9, max(0.1, beta)), 6))
    return result


def adjust(r, area, beta):
    # Cap extrapolation, retaining the original listing and flagging outliers separately.
    return r["monthly_rent"] * max(0.5, min(2, area / r["area_sqm"])) ** beta


def blend(local, anchor, support, k):
    if anchor is None or not k:
        return local
    if local is None:
        return anchor
    # Limit the leverage of one unusual quote, without deleting the observation.
    weight = support / (support + k)
    return anchor * exp(weight * max(-log(3), min(log(3), log(local / anchor))))


class Estimator:
    def __init__(self, train):
        if any(r["split"] != "train" for r in train):
            raise ValueError("Non-training sample")
        self.original = ml.blocks(train)
        self.pairs = ml.link(train)
        self.robust = ml.condense(train, self.pairs, "high")
        self.cells = ml.blocks(self.robust)
        self.params = elasticity(self.robust)
        self.region = defaultdict(list)
        self.neighbors = defaultdict(list)
        self.cache = {}
        for key, rows in self.cells.items():
            r = rows[0]
            if trusted(r):
                self.region[r["city"], r["district"], r["layout"]].append(
                    median(x["monthly_rent"] for x in rows)
                )
                self.neighbors[r["city"], r["district"], r["layout"]].append(
                    (key, Point(lat=r["lat"], lng=r["lng"]))
                )

    def nearby(self, r):
        k = cell(r)
        if k in self.cache:
            return self.cache[k]
        candidates = self.neighbors[r["city"], r["district"], r["layout"]]
        if not candidates or not trusted(r):
            return []
        distances = distances_km(Point(lat=r["lat"], lng=r["lng"]), [p for _, p in candidates])
        keys = [
            candidates[i][0]
            for i in np.argsort(distances, kind="stable")
            if candidates[i][0] != k and 0.08 <= distances[i] <= 3
        ][:12]
        self.cache[k] = [self.cells[key] for key in keys]
        return self.cache[k]

    def evidence(self, r):
        original = self.original.get(cell(r), [])
        local = self.cells.get(cell(r), [])
        neighbors = self.nearby(r)
        area = r.get("area_sqm")
        beta = self.params.get(r["layout"], {}).get("slope", 0.5)

        def mid(group, target):
            return (
                median(adjust(x, target, beta) if target else x["monthly_rent"] for x in group)
                if group
                else None
            )

        nearby = median(mid(g, None) for g in neighbors) if len(neighbors) >= 3 else None
        scaled = median(mid(g, area) for g in neighbors) if len(neighbors) >= 3 else None
        gap = abs(area / median(x["area_sqm"] for x in original) - 1) if original and area else None
        effective = (
            sum(1 / (1 + (log(area / x["area_sqm"]) / 0.35) ** 2) for x in local) if area else len(local)
        )
        region = self.region[r["city"], r["district"], r["layout"]]
        return dict(
            district_median=median(region) if region else None,
            unit_price=area * median(x["monthly_rent"] / x["area_sqm"] for x in original)
            if original and area
            else None,
            n=len(original),
            robust_n=len(local),
            baseline=mid(original, None),
            dedup=mid(local, None),
            adjusted=mid(local, area),
            area_gap=gap,
            nearby_n=len(neighbors),
            anchor=nearby,
            area_anchor=scaled,
            area_support=effective,
        )


def estimate(evidence, weights):
    e = evidence
    if not e["n"]:
        return dict(typical=None, sized=None)
    return dict(
        typical=blend(e["dedup"], e["anchor"], e["robust_n"], weights["typical"]),
        sized=blend(e["adjusted"], e["area_anchor"], e["area_support"], weights["sized"]),
    )


def tune(train):
    # One deterministic training-only probe per multi-listing cell. No external observations.
    inner, probes = [], []
    for rows in ml.blocks(train).values():
        if len(rows) < 2:
            inner.extend(rows)
            continue
        probe = min(rows, key=priority)
        rest = [r for r in rows if not area_overlap(probe["area_sqm"], r["area_sqm"])]
        if rest:
            inner.extend(rest)
            probes.append(probe)
        else:
            inner.extend(rows)
    model = Estimator(inner)
    folds = [(model.evidence(r), r["monthly_rent"]) for r in probes if trusted(r)]
    choices = {}
    losses = {}
    for name in ["typical", "sized"]:
        grid = []
        for k in (0, 0.5, 1, 2, 4, 8):
            errors = [abs(log(estimate(e, dict(typical=k, sized=k))[name] / price)) for e, price in folds]
            grid.append(dict(weight=k, mean_abs_log=round(mean(errors), 6) if errors else None))
        choices[name] = min(grid, key=lambda v: v["mean_abs_log"])["weight"] if folds else 0
        losses[name] = grid
    return choices, dict(n=len(folds), grid=losses, selected=choices)


def metrics(records, method):
    if not records:
        return None
    errors = np.array([r[method] - r["actual"] for r in records])
    ape = np.abs(errors) / np.array([r["actual"] for r in records])
    return dict(
        n=len(records),
        mae=round(float(np.abs(errors).mean()), 2),
        mdape=round(float(np.median(ape)) * 100, 2),
        p90ape=round(float(np.percentile(ape, 90)) * 100, 2),
        median_bias=round(float(np.median(errors)), 2),
        hit20=int((ape <= 0.2).sum()),
        within20=round(float((ape <= 0.2).mean()) * 100, 2),
    )


def paired_ci(rows, method):
    # Paired block bootstrap: resample whole communities, keeping their layouts together.
    groups = ml.group(rows, "community_id")
    if len(groups) < 2:
        return None
    blocks = [
        np.array([[abs(r[method] - r["actual"]), abs(r["baseline"] - r["actual"]), r["actual"]] for r in g])
        for g in groups.values()
    ]
    rng = np.random.default_rng(4521)
    changes = []
    for sample in rng.integers(len(blocks), size=(1000, len(blocks))):
        a, b, y = np.concatenate([blocks[i] for i in sample]).T
        changes.append(
            [
                np.mean(a - b),
                100 * (np.median(a / y) - np.median(b / y)),
                100 * (np.mean(a / y <= 0.2) - np.mean(b / y <= 0.2)),
            ]
        )
    return {
        k: [round(float(n), 2) for n in v]
        for k, v in zip(("mae", "mdape_pp", "hit_pp"), np.percentile(changes, [2.5, 97.5], axis=0).T)
    }


def evaluate(model, targets, train, weights):
    results = []
    for r, reason in eligible_for_test(targets, train):
        # No target price is supplied to the estimator.
        fields = {
            k: r[k]
            for k in (
                "city",
                "district",
                "community_id",
                "layout",
                "area_sqm",
                "lat",
                "lng",
                "coord_confidence",
            )
        }
        evidence = model.evidence(fields)
        preds = estimate(evidence, weights)
        away10 = all(
            abs(r["area_sqm"] - x["area_sqm"]) > max(2, 0.1 * min(r["area_sqm"], x["area_sqm"]))
            for x in model.original.get(cell(r), [])
        )
        results.append(
            dict(
                key=ml.identity(r),
                split=r["split"],
                screen=reason,
                away10=int(away10),
                **fields,
                **evidence,
                **preds,
                actual=r["monthly_rent"],
            )
        )
    for row in results:
        for k, v in row.items():
            if isinstance(v, float) and k not in {"lat", "lng"}:
                row[k] = round(v, 6)
    return results


def report_checks(results):
    main = [r for r in results if r["screen"] == "independent"]
    matched = [r for r in main if r["n"]]
    reference_only = [r for r in main if not r["n"] and r["anchor"] is not None]
    unscreened = [r for r in results if r["n"] and r["screen"] != "unverified_location"]
    groups = dict(
        matched=matched,
        unfiltered=unscreened,
        singleton=[r for r in matched if r["n"] == 1],
        two_to_five=[r for r in matched if 2 <= r["n"] < 6],
        low=[r for r in matched if r["n"] < 6],
        six=[r for r in matched if r["n"] >= 6],
        large_gap=[r for r in matched if r["area_gap"] > 0.20],
        small_gap=[r for r in matched if r["area_gap"] <= 0.20],
        away10=[r for r in matched if r["away10"]],
        one=[r for r in matched if r["layout"] == "1br"],
        two=[r for r in matched if r["layout"] == "2br"],
    )
    groups.update(ml.group(matched, "district"))
    methods = ["baseline", "dedup", "unit_price", "adjusted", "typical", "sized"]
    comparisons = {k: {m: metrics(rows, m) for m in methods} for k, rows in groups.items()}
    equal = []
    for rows in ml.blocks(matched).values():
        equal.append({method: median(r[method] for r in rows) for method in methods + ["actual"]})
    comparisons["equal_cell"] = {m: metrics(equal, m) for m in methods}
    return dict(
        targets=len(results),
        screen=Counter(r["screen"] for r in results),
        matched=len(matched),
        groups=len(ml.group(matched, "community_id")),
        cells=len(equal),
        no_cell=len(main) - len(matched),
        no_estimate=len(main) - len(matched) - len(reference_only),
        near_only={m: metrics(reference_only, m) for m in ["district_median", "anchor", "area_anchor"]},
        comparison=comparisons,
        ci={m: paired_ci(matched, m) for m in ("typical", "sized")},
    )


def evaluate_holdout(eligible, external):
    train = [r for r in eligible if r["split"] == "train"]
    tests = [r for r in eligible if r["split"] == "external"]
    extra = [r for r in eligible if r["split"] == "mixed" and r["fresh"]]
    if (
        any(r["family"] == external for r in train)
        or any(r["family"] != external or not r["fresh"] for r in tests)
        or {ml.identity(r) for r in train} & {ml.identity(r) for r in tests + extra}
    ):
        raise ValueError("Split leakage")
    weights, selection = tune(train)
    model = Estimator(train)
    reviews = evaluate(model, tests, train, weights)
    secondary = evaluate(model, extra, train, weights)
    report = dict(
        selection=selection,
        elasticity=model.params,
        training=len(train),
        train_sources=Counter(r["source_id"] for r in train),
        external=report_checks(reviews),
        mixed=report_checks(secondary),
    )
    estimates = []
    for row in ml.summaries(train, model.pairs).values():
        info = model.evidence(dict(row, area_sqm=row["area_median"]))
        pred = estimate(info, weights)
        estimates.append(
            dict(
                row,
                typical=round(pred["typical"], 2),
                at_median_area=round(pred["sized"], 2),
                neighbors=info["nearby_n"],
                reference_only=int(row["rent_confidence"] == "low" or not trusted(row)),
            )
        )
    return report, reviews + secondary, estimates
