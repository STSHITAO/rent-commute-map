"""Rebuild an isolated multi-source SQLite snapshot from immutable observation pages."""

import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from statistics import median

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRegistry
from backend.app.db.quality_gate import ListingMatches
from backend.app.db.raw_store import RawObservationStore
from backend.app.db.release_files import atomic_json
from backend.app.db.rent_aggregation import _latest_rows
from backend.app.db.rent_contract import local_day, parse_instant, timestamp
from backend.collection import linkage as ml
from backend.collection.batches import _persist, _sample_window
from backend.collection.client import BASE, classify, clean
from backend.collection.entities import coverage, load_points, read, resolve
from backend.collection.storage import put


def intake(plan, runs, config, registry):
    files = [BASE / p for p in plan.get("inputs", [])]
    files += [BASE / "multi/pages" / name for name in runs]
    baseline = []
    if plan.get("baseline"):
        prior = BASE / plan["baseline"]
        baseline = read(prior / "listings.json")
        files.insert(0, prior / "pages")
    pages, history, seen = [], [], set()
    for path in files:
        if not path.is_dir():
            raise ValueError(f"Unknown collection directory {path}")
        for file in sorted(path.glob("*.json")):
            p = read(file)
            source = p["source"]
            at = timestamp(p["observed_at"])
            if (source, p["url"], at) in seen:
                continue
            seen.add((source, p["url"], at))
            record = registry.require_local(source, local_day(parse_instant(at), config))
            counts = Counter(p["metrics"])
            rows = []
            for raw in p["rows"]:
                if raw["source_id"] != source or timestamp(raw["observed_at"]) != at:
                    raise ValueError("Observation outside source or page time")
                try:
                    r = clean(raw, plan, source, at)
                except ValueError as exc:
                    counts[str(exc)] += 1
                    continue
                rows.append(r)
                history.append(dict(r, family=record.family))
            counts["accepted"] = len(rows)
            if sum(counts.values()) != 2 * counts["cards"]:
                raise ValueError("Page totals do not balance")
            pages.append(
                dict(
                    p,
                    rows=rows,
                    metrics=dict(counts),
                    rejected=p.get("rejected", []),
                    search_form=p.get("search_form"),
                    digest=sha256(file.read_bytes()).hexdigest(),
                )
            )
    if not history:
        raise ValueError("No valid observations")
    # A listing can be rendered twice on one page. Keep the page denominator and one event per instant.
    events = {}
    for r in history:
        key = ml.identity(r), r["observed_at"]
        if key in events and events[key] != r:
            raise ValueError("Conflicting observations in the same instant")
        events[key] = r
    return pages, list(events.values()), baseline


def archive(directory, config, pages, assignment, entities, registry, cities, district):
    # The raw store has a closed schema. Research-only attributes and unknown modes live in research.db.
    usable, catalog, assigned = [], {}, {}
    for p in pages:
        rows = []
        for r in p["rows"]:
            if r["rental_type"] == "unknown" or r["product"] in {"office", "shop", "commercial_apartment"}:
                continue
            item = {k: v for k, v in r.items() if k not in ("product", "review", "issuer")}
            if r["product"] == "serviced_apartment":
                item["rental_type"] = "serviced_apartment"
            ref = assignment[r["community_name"]]
            cid = ref["community_id"]
            if ref["coordinate_source"]:
                place = entities[cid]
                aliases = catalog.setdefault(
                    cid,
                    dict(
                        community_id=cid,
                        district=district,
                        name=place["name"],
                        aliases=[],
                        lat=place["lat"],
                        lng=place["lng"],
                        coord_type="wgs84",
                        coordinate_source=place["coordinate_source"] + ":" + str(place["origin"]),
                        verification_status="verified",
                        catalog_version="local-research-v1",
                    ),
                )["aliases"]
                if r["community_name"] != place["name"] and r["community_name"] not in aliases:
                    aliases.append(r["community_name"])
                assigned[r["community_name"]] = {"id": cid}
                item["community_id"] = cid
            rows.append(item)
        if rows:
            usable.append(dict(p, rows=rows))
    if not usable:
        return dict(batches=0)
    days = sorted(local_day(parse_instant(p["observed_at"]), config) for p in usable)
    window = _sample_window(days[0], days[-1])
    store = RawObservationStore(directory / "raw_observations.db", cities, registry)
    args = dict(city=config.city_id, district=district)
    ids, _ = _persist(store, usable, window, catalog, assigned, **args)
    _, replayed = _persist(store, usable, window, catalog, assigned, **args)
    if replayed != len(ids):
        raise ValueError("Non-idempotent replay")
    with store.read() as db:
        _, current = _latest_rows(db, window, ids, config, datetime.now(timezone.utc), ListingMatches())
        matched = db.execute("SELECT count(*) FROM rent_observations").fetchone()[0]
        pending = db.execute("SELECT count(*) FROM unmatched_observations WHERE status='pending'").fetchone()[
            0
        ]
        total = db.execute("SELECT count(*) FROM collection_batches").fetchone()[0]
        if total != len(ids):
            raise ValueError("Use a different output directory for a changed sample")
        return dict(batches=total, replayed=replayed, matched=matched, pending=pending, latest=len(current))


def in_scope(r):
    return (
        r["rental_type"] == "entire"
        and r["product"] in {"residential", "housing_candidate"}
        and r["rule"] not in {"ambiguous", "conflict"}
    )


def profile(rows):
    if not rows:
        return dict(n=0)
    # Fixed RMB/month bands, not estimated on the test data.
    return dict(
        **ml.distribution(rows),
        layouts=dict(Counter(r["layout"] for r in rows)),
        bands=dict(
            Counter(
                "low" if r["monthly_rent"] < 2000 else "middle" if r["monthly_rent"] < 3500 else "high"
                for r in rows
            )
        ),
    )


def source_report(sources, latest, pages, base_ids, pairs, train):
    srcs = {}
    seen_ids, seen_names = set(), set()
    linked = {v for p in pairs if p["level"] != "L2" for v in (p["left_id"], p["right_id"])}

    def cells6(rows):
        return {k for k, g in ml.blocks(rows).items() if len(g) >= 6}

    for source in sources:
        ps = [p for p in pages if p["source"] == source]
        if not ps:
            continue
        metrics = sum((Counter(p["metrics"]) for p in ps), Counter())
        subset = [r for r in latest if r["source_id"] == source]
        clean = [r for r in subset if in_scope(r)]
        pool = [r for r in train if r["source_id"] == source]
        without = [r for r in train if r["source_id"] != source]
        previous = [r for r in train if ml.identity(r) in seen_ids]
        communities = {r["community_id"] for r in pool}
        unique = communities - {r["community_id"] for r in without}
        elapsed = [p["seconds"] for p in ps if p.get("seconds") is not None]
        srcs[source] = dict(
            pages=len(ps),
            timed_pages=len(elapsed),
            seconds=round(sum(elapsed), 2) if elapsed else None,
            median_seconds=round(median(elapsed), 2) if elapsed else None,
            max_seconds=max(elapsed, default=None),
            metrics=dict(metrics),
            latest=len(subset),
            matched=sum(bool(r["coordinate_source"]) for r in subset),
            fresh=sum(ml.identity(r) not in base_ids for r in subset),
            l1=metrics["accepted"] - len(subset),
            products=dict(Counter(r["product"] for r in subset)),
            modes=dict(Counter(r["rental_type"] for r in subset)),
            layouts=dict(Counter(r["layout"] for r in subset)),
            eligible=len(clean),
            flagged=sum(bool(r["review"]) for r in subset),
            cross_risk=sum(ml.identity(r) in linked for r in subset),
            train=profile(pool),
            unique_communities=len(unique),
            exclusive_six=len(cells6(train) - cells6(without)),
            new_communities=len(communities - seen_names),
            new_six=len(cells6(previous + pool) - cells6(previous)),
        )
        seen_names |= communities
        seen_ids.update(ml.identity(r) for r in pool)
    return srcs


def flag_outliers(train):
    for bucket in ml.blocks(train).values():
        if len(bucket) < 6:
            continue
        med = median(r["monthly_rent"] for r in bucket)
        mad = median(abs(r["monthly_rent"] - med) for r in bucket)
        for r in bucket:
            if abs(r["monthly_rent"] - med) > max(0.5 * med, 4.5 * mad):
                r["review"].append("local_price_dispersion")


def build(plan, runs, directory):
    start = time.monotonic()
    registry, cities = SourceRegistry.load(), CityConfigRegistry.load()
    config = cities[plan["city"]]
    pages, history, baseline = intake(plan, runs, config, registry)
    base_ids = {ml.identity(r) for r in baseline}
    external = plan["external_family"]
    times = sorted(set(r["observed_at"] for r in history))
    first, last = (local_day(parse_instant(t), config) for t in [times[0], times[-1]])
    _sample_window(first, last)
    for r in history:
        r["split"] = ml.split(r, base_ids, external)
    points = load_points(plan)
    reviewed = read(BASE / plan["aliases"]) if plan.get("aliases") else {}
    for aliases in plan.get("additional_aliases", []):
        if (BASE / aliases).exists():
            reviewed.update(read(BASE / aliases))
    limit = config.rent_collection.catalog_match_max_m
    names = {r["community_name"] for r in history + baseline}
    mapping, entities, evidence, conflicts = resolve(names, plan, points, reviewed, limit)
    for r in history:
        r.update(mapping[r["community_name"]])
        if r["product"] in ("residential", "housing_candidate"):
            r["product"] = classify(r["name"], r["product"])
            if r["name"] in plan.get("mixed_use", []):
                r["product"] = "mixed_use"
            if r["community_name"] in plan.get("district_review", []):
                r["product"] = "district_review"
    latest = ml.latest(history)
    pairs = ml.link(latest)
    risk = defaultdict(set)
    for p in pairs:
        for key in ("left_id", "right_id"):
            risk[p[key]].add(p["status"])
    for r in latest:
        marks = risk[ml.identity(r)]
        r["duplicate_evidence"] = "high" if "high" in marks else "uncertain" if marks else "none"
    eligible = [r for r in latest if in_scope(r)]
    train = [r for r in eligible if r["split"] == "train"]
    hold = [r for r in eligible if r["split"] != "train"]
    flag_outliers(train)
    sources = [s for s in plan["sources"] if any(p["source"] == s for p in pages)]
    comparison, methods, detail = ml.comparisons(train, sources, pairs)
    contrasts = ml.contrasts(train)
    validation, checks = ml.validate(train, hold, pairs, external)
    stats = list(ml.summaries(train, pairs).values())
    residential = list(ml.summaries([r for r in train if r["product"] == "residential"], pairs).values())

    def filter_reason(r):
        if r["rental_type"] != "entire":
            return "mode_" + r["rental_type"]
        if r["product"] not in {"residential", "housing_candidate"}:
            return "product_" + r["product"]
        if r["rule"] in {"ambiguous", "conflict"}:
            return "entity_" + r["rule"]
        return "eligible"

    failures = [
        dict(digest=p["digest"], source_id=p["source"], reason=k, count=v)
        for p in pages
        for k, v in p["metrics"].items()
        if k not in {"accepted", "cards"} and v
    ]
    diagnostic = defaultdict(list)
    for r in latest:
        if r["split"] == "train":
            diagnostic[r["rental_type"], r["product"], r["layout"]].append(r)
    missing = Counter(r["community_name"] for r in latest if not r["coordinate_source"])
    directory.mkdir(parents=True, exist_ok=True)
    products = [
        dict(rental_type=k[0], product=k[1], layout=k[2], **profile(v)) for k, v in sorted(diagnostic.items())
    ]
    report = dict(
        city=plan["city"],
        district=plan["district"],
        observed_from=times[0],
        observed_to=times[-1],
        pages=len(pages),
        cards=sum(p["metrics"]["cards"] for p in pages),
        observations=len(history),
        active=len(latest),
        new_ids=sum(ml.identity(r) not in base_ids for r in latest),
        sources=source_report(sources, latest, pages, base_ids, pairs, train),
        baseline=coverage(baseline, plan, points, reviewed, limit, mapping),
        all_geo=coverage(latest, plan, points, reviewed, limit, mapping),
        eligible_geo=coverage(eligible, plan, points, reviewed, limit, mapping),
        split=dict(Counter(r["split"] for r in eligible)),
        comparisons=comparison,
        filters={s: dict(Counter(filter_reason(r) for r in latest if r["source_id"] == s)) for s in sources},
        rejections=dict(sum((Counter({x["reason"]: x["count"]}) for x in failures), Counter())),
        review_flags=dict(Counter(k for r in latest for k in r["review"])),
        sample_dates=sorted({str(local_day(parse_instant(t), config)) for t in times}),
        strict_residential=ml.footprint([r for r in train if r["product"] == "residential"]),
        sensitivity=methods,
        validation=validation,
        products=products,
        pairs=dict(Counter(p["level"] + "_" + p["status"] for p in pairs)),
        risk=dict(Counter(r["duplicate_evidence"] for r in latest)),
        source_gap_count=len(contrasts),
        source_gap_median=median(abs(r["difference"]) for r in contrasts) if contrasts else None,
    )
    # Price comparisons use only non-holdout observations, at constant layout.
    for_stage = {
        "before_product_filter": [
            r for r in latest if r["split"] == "train" and r["rental_type"] == "entire"
        ],
        "residential_candidates": train,
        "explicit_residential_filter": [r for r in train if r["product"] == "residential"],
    }
    report["cleaning_comparison"] = {
        stage: {layout: profile(rows) for layout, rows in ml.group(sample, "layout").items()}
        for stage, sample in for_stage.items()
    }
    report["baseline_delta"] = dict(
        retained=sum(
            bool(r["coordinate_source"]) and bool(mapping[r["community_name"]]["lat"]) for r in baseline
        ),
        added=sum(not r["coordinate_source"] and bool(mapping[r["community_name"]]["lat"]) for r in baseline),
        withdrawn=sum(
            bool(r["coordinate_source"]) and not mapping[r["community_name"]]["lat"] for r in baseline
        ),
    )
    report["raw"] = archive(directory, config, pages, mapping, entities, registry, cities, plan["district"])
    # Rebuild into a sibling file; existing successful snapshot is replaced only after all checks pass.
    path = directory / "research.db"
    temp = path.with_suffix(".building")
    if temp.exists():
        raise ValueError("Previous build incomplete, choose a new output name")
    with closing(sqlite3.connect(temp)) as db, db:
        put(db, "pages", [{k: v for k, v in p.items() if k != "rows"} for p in pages], "digest")
        put(db, "quarantine", failures, "digest reason")
        put(
            db,
            "observations",
            [{k: v for k, v in r.items() if k != "duplicate_evidence"} for r in history],
            "city source_id source_listing_id observed_at",
        )
        db.execute("""CREATE VIEW repeat_observations AS SELECT city,source_id,source_listing_id,
                    count(*) AS observations,min(observed_at) AS first_at,max(observed_at) AS last_at,
                    'confirmed_repeat_id' AS evidence FROM observations GROUP BY city,source_id,source_listing_id
                    HAVING count(*)>1""")
        put(db, "latest", latest, "city source_id source_listing_id")
        put(db, "residential_only", residential, "community_id layout")
        put(db, "entities", list(entities.values()), "community_id")
        put(db, "aliases", [dict(label=k, **v) for k, v in mapping.items()], "label")
        put(db, "community_sources", evidence, "community_id source origin")
        put(
            db,
            "catalog_points",
            [
                dict(
                    origin=p["community_id"],
                    source=p["source"],
                    city=p["city"],
                    district=p["district"],
                    name=p["name"],
                    lat=p["point"].lat,
                    lng=p["point"].lng,
                    original_lat=p["lat"],
                    original_lng=p["lng"],
                    original_crs=p["coord_type"],
                    source_url=p["source_url"],
                    license=p["license"],
                )
                for p in points
            ],
            "source origin",
        )
        put(db, "candidate_pairs", pairs, "left_id right_id")
        put(db, "rents", stats, "community_id layout")
        put(db, "strategies", detail, "strategy community_id layout")
        put(db, "source_differences", contrasts, "community_id layout source_a source_b")
        put(db, "validation", checks, "key")
        put(db, "products", products, "rental_type product layout")
        db.execute("CREATE INDEX by_cell ON latest(community_id,layout,split)")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity failure")
    temp.replace(path)
    report["build_seconds"] = round(time.monotonic() - start, 2)
    for name, data in dict(
        report=report,
        communities=entities,
        rents=stats,
        conflicts=conflicts,
        residential_only=residential,
        reviewed_aliases=reviewed,
        baseline_mapping={r["community_name"]: mapping[r["community_name"]] for r in baseline},
        unmatched=[dict(label=k, ids=v, reason=mapping[k]["rule"]) for k, v in missing.most_common()],
        sensitivity=detail,
        comparisons=contrasts,
        validation=checks,
    ).items():
        atomic_json(directory / (name + ".json"), data)
    return report
