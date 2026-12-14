"""Independent comparison of prior observations against new issuer listings and public indices."""

import re
from collections import Counter, defaultdict
from datetime import date
from statistics import mean, median

from backend.collection import linkage as ml
from backend.collection import snapshot as mr
from backend.collection.entities import canonical
from backend.collection.validation.market import inspect_url, rank_rows


def ids(items):
    return {ml.identity(x) for x in items}


def groups(items, geo=False):
    return {x["community_id"] for x in items if not geo or x["coordinate_source"]}


def usable(items):
    return [r for r in items if mr.in_scope(r)]


def cells6(items):
    return {k for k, v in ml.blocks(items).items() if len(v) >= 6}


def footprint(items):
    return dict(
        n=len(items),
        groups=len(groups(items)),
        located=len(groups(items, True)),
        geocoded_rows=sum(bool(r["coordinate_source"]) for r in items),
        cells=len(ml.blocks(items)),
        six=len(cells6(items)),
    )


def deltas(items, base):
    return dict(
        **footprint(items),
        added_groups=len(groups(items) - groups(base)),
        added_located=len(groups(items, True) - groups(base, True)),
        six_gained=len(cells6(base + items) - cells6(base)),
    )


def no_link(items):
    return [r for r in items if r["duplicate_evidence"] == "none"]


def risk(items):
    return dict(Counter(r["duplicate_evidence"] for r in items))


def issuer_table(observed, previous, pilot_keys, pairs):
    old = ids(previous)
    participants = defaultdict(set)
    for p in pairs:
        for side in ("left_id", "right_id"):
            participants[p["level"]].add(p[side])
    result = []
    for issuer, batch in ml.group(observed, "issuer").items():
        new = [x for x in batch if ml.identity(x) not in old]
        good = usable(new)
        strict = no_link(good)
        result.append(
            dict(
                issuer=issuer or "未识别机构",
                ids=len(batch),
                one=sum(x["layout"] == "1br" for x in batch),
                two=sum(x["layout"] == "2br" for x in batch),
                communities=len(groups(batch)),
                eligible=len(usable(batch)),
                fresh=len(new),
                fresh_eligible=len(good),
                beyond_pilot=len(ids(new) - pilot_keys),
                no_evidence=len(strict),
                strict_located=len(groups(strict, True)),
                strict_communities=len(groups(strict)),
                strict_new_communities=len(groups(strict) - groups(usable(previous))),
                l2_risk=len(ids(good) & participants["L2"]),
                cross_risk=len(ids(good) & participants["L4"]),
                high=sum(x["duplicate_evidence"] == "high" for x in good),
            )
        )
    return sorted(result, key=lambda r: (-r["ids"], r["issuer"]))


def error_summary(data):
    """All signed differences are local median minus external amount, in yuan/month."""
    if not data:
        return {"n": 0}
    diff = [r["local_median"] - r["reference"] for r in data]
    ratio = [d / r["reference"] for d, r in zip(diff, data)]
    return dict(
        n=len(data),
        groups=len(groups(data)),
        cells=len(ml.blocks(data)),
        median_signed=round(median(diff), 2),
        mean_signed=round(mean(diff), 2),
        mae=round(mean(map(abs, diff)), 2),
        medae=round(median(map(abs, diff)), 2),
        mdape_pct=round(100 * median(map(abs, ratio)), 2),
        median_pct=round(100 * median(ratio), 2),
        within20=sum(abs(z) <= 0.2 for z in ratio),
    )


def by_quality(data):
    return {
        key: error_summary([x for x in data if x["local_n"] >= n and (not layout or x["layout"] == layout)])
        for key, n, layout in [
            ("all", 1, None),
            ("one", 1, "1br"),
            ("two", 1, "2br"),
            ("three", 3, None),
            ("six", 6, None),
        ]
    }


def comparison(r, ref, value):
    return dict(
        community_id=r["community_id"],
        name=r["name"],
        layout=r["layout"],
        local_n=ref["n"],
        local_median=ref["median"],
        reference=value,
        local_minus_reference=ref["median"] - value,
        pct=round(100 * (ref["median"] - value) / value, 2),
    )


def agency_check(old, today, source):
    # A frozen training pool, no municipal data or prior holdouts at any step.
    pool = [r for r in usable(old) if r["split"] == "train" and r["family"] != source]
    links = ml.link(pool)
    refs = ml.summaries(pool, links)
    robust = ml.summaries(pool, links, "high")
    pool_by_cell = ml.blocks(pool)
    # The main linkage uses rent. As a sensitivity check, screen similar sizes without looking at rent.
    old_ids = ids(old)
    pairs = []
    for r in usable(today):
        ref = refs.get((r["community_id"], r["layout"]))
        if not ref or not ref["coordinate_source"] or r["coord_confidence"] in {"tentative", "none"}:
            continue
        key = (r["community_id"], r["layout"])
        near = [
            x["monthly_rent"]
            for x in pool_by_cell[key]
            if abs(x["area_sqm"] - r["area_sqm"]) <= 0.1 * r["area_sqm"]
        ]
        pairs.append(
            dict(
                **comparison(r, ref, r["monthly_rent"]),
                robust_median=robust[key]["median"],
                robust_n=robust[key]["n"],
                size_overlap=any(
                    abs(x["area_sqm"] - r["area_sqm"]) <= max(2, 0.05 * min(x["area_sqm"], r["area_sqm"]))
                    for x in pool_by_cell[key]
                ),
                near_n=len(near),
                near_median=median(near) if near else None,
                area_sqm=r["area_sqm"],
                local_area_median=ref["area_median"],
                issuer=r["issuer"] or "未识别机构",
                listing_key=ml.identity(r),
                evidence=r["duplicate_evidence"],
                fresh=ml.identity(r) not in old_ids,
            )
        )
    fresh = [x for x in pairs if x["fresh"]]
    out = {"train": len(pool), "sources": sorted({r["source_id"] for r in pool})}
    for k, subset in (("day", pairs), ("fresh", fresh)):
        selected = [x for x in subset if x["evidence"] == "none"]
        out[k] = by_quality(subset)
        out[k + "_screened"] = by_quality(selected)
        out[k + "_size_only"] = by_quality([x for x in subset if not x["size_overlap"]])
        if selected:
            worst = max(selected, key=lambda x: abs(x["local_minus_reference"]))
            out[k + "_without_largest_gap"] = error_summary([x for x in selected if x is not worst])
        out[k + "_without_street_labels"] = error_summary(
            [x for x in selected if not re.search(r"(路|巷|街|道|里弄)$", x["name"])]
        )
        out[k + "_area10"] = by_quality(
            [dict(x, local_n=x["near_n"], local_median=x["near_median"]) for x in selected if x["near_n"]]
        )
        out[k + "_same_area_pool"] = by_quality([x for x in selected if x["near_n"]])
        out[k + "_high"] = by_quality(
            [dict(x, local_n=x["robust_n"], local_median=x["robust_median"]) for x in selected]
        )
        # Give each home-type cell one vote as a concentration check.
        out[k + "_equal_cell"] = by_quality(
            [dict(b[0], reference=median(x["reference"] for x in b)) for b in ml.blocks(selected).values()]
        )
    return out, pairs


def market_key(label, district):
    name = canonical(label).removesuffix("(" + district.removesuffix("区") + ")")
    # Preserve the actual phase and directional qualifiers.
    return re.sub(r"\(([0-9]+期|[东西南北]区)\)", r"\1", name)


def market_rows(reports, plan):
    """Consolidate repeated rank entries and flag conflicting amounts; keep dated reports apart."""
    grouped = defaultdict(list)
    for report in reports:
        sid = report["source_id"]
        when = date.fromisoformat(report["read_date"])
        family = inspect_url(sid, report["url"], when)
        if any(report[f] != plan[f] for f in ("city", "district")):
            raise ValueError("Market report out of scope")
        if "tokens" in report:
            tokens = report["tokens"]
            if (
                tokens[:5] != ["一室", "二室", "三室", "四室", "四室以上"]
                or rank_rows(tokens[5:], report["area"]) != report["rows"]
            ):
                raise ValueError("Report rank validation failed")
        if (
            report["area"] == plan["district"].removesuffix("区")
            and report["url"] != plan["market_reports"][sid]
        ):
            raise ValueError("Wrong district URL")
        for room, kind, label, value in report["rows"]:
            if room not in (1, 2) or kind not in {"high", "low", "up", "down"} or not 0 < value < 1000000:
                raise ValueError("Invalid market row")
            key = (
                sid,
                family,
                report["read_date"],
                report["url"],
                market_key(label, plan["district"]),
                f"{room}br",
            )
            grouped[key].append((kind, label, value))
    facts = []
    for (sid, family, day, url, key, layout), block in grouped.items():
        prices = {v[2] for v in block}
        facts.append(
            dict(
                source=sid,
                family=family,
                read_date=day,
                url=url,
                label=block[0][1],
                key=key,
                layout=layout,
                amount=block[0][2] if len(prices) == 1 else None,
                rank_entries=len(block),
                categories=",".join(sorted({x[0] for x in block})),
            )
        )
    return facts


def market_check(reports, plan, old, reference, aliases):
    if len({item["read_date"] for item in reports}) > 1:
        raise ValueError("Compare a single market report cohort")
    facts = market_rows(reports, plan)
    grouped = defaultdict(set)
    places = {}
    blocked = set()
    for r in aliases:
        for label in [r["name"], r["label"]]:
            k = market_key(label, plan["district"])
            if r["rule"] in {"ambiguous", "conflict"}:
                blocked.add(k)
            else:
                grouped[k].add(r["community_id"])
                places[r["community_id"]] = r["name"]
    old_groups = groups(old)
    cells = {(x["community_id"], x["layout"]): x for x in reference}
    trace = []
    for x in facts:
        candidates = grouped[x["key"]]
        cid = next(iter(candidates)) if len(candidates) == 1 and x["key"] not in blocked else None
        local = cells.get((cid, x["layout"]))
        reason = (
            "inconsistent_rank"
            if x["amount"] is None
            else "ambiguous"
            if len(candidates) > 1 or x["key"] in blocked
            else "not_in_base"
            if cid not in old_groups
            else "no_training_cell"
            if not local
            else "weak_location"
            if not local["coordinate_source"] or local["coord_confidence"] == "tentative"
            else "matched"
        )
        trace.append(
            dict(
                **x,
                community_id=cid,
                name=places.get(cid),
                reason=reason,
                local_n=local["n"] if local else None,
                local_median=local["median"] if local else None,
                difference=local["median"] - x["amount"] if reason == "matched" else None,
            )
        )
    result = {}
    matched = [x for x in trace if x["reason"] == "matched"]

    def one_per_cell(batch):
        out = []
        for key, b in ml.blocks(batch).items():
            # Same-family price indices cannot contribute two independent votes.
            prices = {s: median(v["amount"] for v in a) for s, a in ml.group(b, "source").items()}
            out.append(
                dict(
                    **comparison(b[0], cells[key], median(prices.values())),
                    sources=",".join(sorted(prices)),
                    anjuke=prices.get("anjuke"),
                    wuba=prices.get("wuba"),
                )
            )
        return out

    for sid, subset in ml.group(trace, "source").items():
        check = one_per_cell([x for x in subset if x["reason"] == "matched"])
        result[sid] = dict(
            raw=sum(x["rank_entries"] for x in subset),
            unique=len(subset),
            labels=len({x["key"] for x in subset}),
            matched_names=len({x["community_id"] for x in subset if x["community_id"] in old_groups}),
            outcomes=dict(Counter(x["reason"] for x in subset)),
            errors=by_quality(check),
        )
    all_cells = one_per_cell(matched)
    # Compare the two published boards themselves, independent of local coverage.
    by_name = defaultdict(dict)
    for x in trace:
        if x["amount"]:
            by_name[x["key"], x["layout"]][x["source"]] = x["amount"]
    both = [abs(x["anjuke"] - x["wuba"]) for x in by_name.values() if {"anjuke", "wuba"} <= x.keys()]
    common = [r for r in all_cells if r["anjuke"] is not None and r["wuba"] is not None]
    stable = [r for r in all_cells if r not in common or r["anjuke"] == r["wuba"]]
    result.update(
        distinct_mapped_groups=len({x["community_id"] for x in trace if x["community_id"] in old_groups}),
        same_price_or_single_site=by_quality(stable),
        same_family=by_quality(all_cells),
        combined_labels=len({x["key"] for x in trace}),
        combined_name_layouts=len(by_name),
        both=len(both),
        identical=both.count(0),
        pair_mae=round(mean(both), 2) if both else None,
    )
    return result, trace, all_cells
