"""Offline descriptive comparisons. Freeze family/ID holdouts before estimating any rent."""

from collections import defaultdict
from hashlib import sha256
from itertools import combinations
from statistics import mean, median

import numpy as np

from backend.app.db.rent_contract import parse_instant


def identity(r):
    return f"{r['city']}:{r['source_id']}:{r['source_listing_id']}"


def split(row, baseline, external):
    if identity(row) in baseline:
        return "train"
    if row["family"] == external:
        return "external"
    digest = sha256(f"wp4b-v1|{row['family']}|{row['source_listing_id']}".encode()).digest()
    return "mixed" if int.from_bytes(digest[:8], "big") % 5 == 0 else "train"


def group(rows, field):
    result = defaultdict(list)
    for r in rows:
        result[r[field]].append(r)
    return result


def latest(history):
    # Only the newest event controls status. Absence from a later page is not an event.
    result = {}
    for r in history:
        key = identity(r)
        if key not in result or parse_instant(r["observed_at"]) > parse_instant(result[key]["observed_at"]):
            result[key] = r
        elif r["observed_at"] == result[key]["observed_at"] and r != result[key]:
            raise ValueError("Conflicting same-time listing")
    return [result[k] for k in sorted(result) if result[k]["listing_status"] == "active"]


def blocks(rows):
    result = defaultdict(list)
    for r in rows:
        result[r["community_id"], r["layout"]].append(r)
    return result


def link(rows):
    # Block by scoped identity + layout. Closely aligned offers are candidates, never proof.
    pairs = []
    for bucket in blocks(rows).values():
        for a, b in combinations(bucket, 2):
            if a["rental_type"] != b["rental_type"]:
                continue
            days = (
                abs((parse_instant(a["observed_at"]) - parse_instant(b["observed_at"])).total_seconds())
                / 86400
            )
            area = abs(a["area_sqm"] - b["area_sqm"])
            price = abs(a["monthly_rent"] - b["monthly_rent"]) / min(a["monthly_rent"], b["monthly_rent"])
            if days > 14 or area > max(2, 0.05 * min(a["area_sqm"], b["area_sqm"])) or price > 0.12:
                continue
            level = "L2" if a["source_id"] == b["source_id"] else "L3" if a["family"] == b["family"] else "L4"
            strong = (
                area <= 0.5
                and price <= 0.01
                and days <= 2
                and a["coordinate_source"]
                and b["coordinate_source"]
                and a["coord_confidence"] != "tentative"
                and b["coord_confidence"] != "tentative"
            )
            pairs.append(
                dict(
                    left_id=identity(a),
                    right_id=identity(b),
                    level=level,
                    status="high" if strong else "uncertain",
                    area_gap=round(area, 3),
                    rent_gap_ratio=round(price, 5),
                    time_gap_days=round(days, 4),
                    community_id=a["community_id"],
                    layout=a["layout"],
                )
            )
    return pairs


def condense(rows, pairs, strategy):
    if strategy not in {"high", "broad", "id"}:
        raise ValueError("Unknown sensitivity strategy")
    if strategy == "id":
        return rows
    edges = defaultdict(set)
    for p in pairs:
        if p["status"] == "high" or strategy == "broad":
            edges[p["left_id"]].add(p["right_id"])
            edges[p["right_id"]].add(p["left_id"])
    # Deterministic greedy clique cover, not connected components. Never collapse A–B–C on A–C absence.
    result = []
    for bucket in blocks(rows).values():
        cliques = []
        for r in sorted(bucket, key=lambda v: (parse_instant(v["observed_at"]), identity(v)), reverse=True):
            key = identity(r)
            for cluster in cliques:
                if cluster <= edges[key]:
                    cluster.add(key)
                    break
            else:
                cliques.append({key})
                result.append(r)
    return result


def quantiles(values):
    return [round(float(n), 2) for n in np.percentile(values, [25, 50, 75])]


def distribution(rows):
    grouped = group(rows, "family")
    ordered = sorted(r["monthly_rent"] for r in rows)
    q1, mid, q3 = quantiles(ordered)
    trim = len(rows) // 10
    return dict(
        n=len(rows),
        source_count=len({r["source_id"] for r in rows}),
        families=len(grouped),
        p25=q1,
        median=mid,
        p75=q3,
        iqr=round(q3 - q1, 2),
        mad=round(median(abs(x - mid) for x in ordered), 2),
        family_median=round(median(median(r["monthly_rent"] for r in g) for g in grouped.values()), 2),
        trimmed_mean=round(mean(ordered[trim : len(rows) - trim]), 2),
        dominant_share=round(max(map(len, grouped.values())) / len(rows), 4),
    )


def summaries(rows, pairs, strategy="id"):
    data = condense(rows, pairs, strategy)
    robust = blocks(condense(rows, pairs, "high"))
    result = {}
    for key, bucket in blocks(data).items():
        r = bucket[0]
        stats = distribution(bucket)
        n_high = len(robust[key])
        coords = min(
            (x["coord_confidence"] for x in bucket), key=["none", "tentative", "single", "corroborated"].index
        )
        level = "low"
        if n_high >= 6 and coords in ("single", "corroborated") and stats["iqr"] <= 0.5 * stats["median"]:
            level = "medium" if stats["families"] >= 2 and stats["dominant_share"] <= 0.8 else "concentrated"
        a1, a2, a3 = quantiles([v["area_sqm"] for v in bucket])
        result[key] = dict(
            **{
                k: r[k]
                for k in (
                    "city",
                    "district",
                    "community_id",
                    "name",
                    "layout",
                    "lat",
                    "lng",
                    "coordinate_source",
                    "coord_type",
                )
            },
            **stats,
            high_sensitivity_n=n_high,
            coord_confidence=coords,
            rent_confidence=level,
            area_p25=a1,
            area_median=a2,
            area_p75=a3,
            observed_from=min(x["observed_at"] for x in bucket),
            observed_to=max(x["observed_at"] for x in bucket),
        )
    return result


def footprint(rows):
    cells = blocks(rows)
    six = {k for k, g in cells.items() if len(g) >= 6}
    located = {k for k in six if cells[k][0]["coordinate_source"]}
    return dict(
        ids=len(rows),
        communities=len({k[0] for k in cells}),
        cells=len(cells),
        six=len(six),
        six_located=len(located),
        communities_six=len({k[0] for k in six}),
    )


def comparisons(train, sources, pairs):
    result = {}
    for s in sources:
        result[s] = footprint([r for r in train if r["source_id"] == s])
    for i in range(2, len(sources) + 1):
        result["+".join(sources[:i])] = footprint([r for r in train if r["source_id"] in sources[:i]])
    sensitivity = {}
    detail = []
    base = summaries(train, pairs)
    for method in ("id", "high", "broad"):
        alt = summaries(train, pairs, method)
        sensitivity[method] = footprint(condense(train, pairs, method))
        for field in ("median", "p25", "p75"):
            deltas = [abs(x[field] - base[k][field]) for k, x in alt.items()]
            changed = [d for d in deltas if d]
            sensitivity[method][field] = dict(
                changed=len(changed),
                max=max(deltas, default=0),
                mean_abs=round(mean(deltas), 2) if deltas else None,
            )
        detail.extend(dict(strategy=method, **v) for v in alt.values())
    return result, sensitivity, detail


def validate(train, hold, pairs, external):
    linked = {v for p in pairs for v in (p["left_id"], p["right_id"])}
    results, checks = {}, []
    for split_name in ("external", "mixed"):
        pool = [r for r in train if split_name == "mixed" or r["family"] != external]
        tests = [r for r in hold if r["split"] == split_name]
        used = [r for r in tests if identity(r) not in linked]
        assert not {identity(r) for r in pool} & {identity(r) for r in used}
        estimates = summaries(pool, pairs)
        output = dict(
            targets=len(tests),
            duplicate_risk=len(tests) - len(used),
            eligible=len(used),
            train=len(pool),
            training_families=sorted({r["family"] for r in pool}),
        )
        covered = []
        for r in used:
            ref = estimates.get((r["community_id"], r["layout"]))
            if not ref or not ref["coordinate_source"] or r["coord_confidence"] == "tentative":
                continue
            row = dict(
                key=identity(r),
                split=split_name,
                observed=r["monthly_rent"],
                n=ref["n"],
                robust_n=ref["high_sensitivity_n"],
                families=ref["families"],
                **{m: ref[m] for m in ("median", "family_median", "trimmed_mean")},
            )
            checks.append(row)
            covered.append(row)
        output["uncovered"] = len(used) - len(covered)
        for label, cohort in [
            ("matched", covered),
            ("multi_family", [r for r in covered if r["families"] >= 2]),
            ("six", [r for r in covered if r["n"] >= 6]),
            ("robust_six", [r for r in covered if r["robust_n"] >= 6]),
        ]:
            metrics = dict(n=len(cohort))
            for method in ("median", "family_median", "trimmed_mean"):
                errors = [abs(c[method] - c["observed"]) for c in cohort]
                metrics[method] = (
                    dict(
                        mae=round(mean(errors), 2),
                        mdape=round(median(e / c["observed"] for e, c in zip(errors, cohort)), 5),
                    )
                    if errors
                    else None
                )
            output[label] = metrics
        results[split_name] = output
    return results, checks


def contrasts(train):
    result = []
    for key, bucket in blocks(train).items():
        parts = group(bucket, "source_id")
        if len(parts) < 2:
            continue
        for a, b in combinations(sorted(parts), 2):
            x, y = (median(r["monthly_rent"] for r in parts[z]) for z in (a, b))
            result.append(
                dict(
                    community_id=key[0],
                    layout=key[1],
                    source_a=a,
                    source_b=b,
                    n_a=len(parts[a]),
                    n_b=len(parts[b]),
                    median_a=x,
                    median_b=y,
                    difference=x - y,
                )
            )
    return result
