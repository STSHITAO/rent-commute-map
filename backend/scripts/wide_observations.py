"""Combine registered list caches and local research tables without a bedroom or anchor-radius cut."""

import argparse
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import yaml

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.release_files import atomic_json
from backend.app.db.rent_contract import local_day, parse_instant, quarter
from backend.collection import linkage as ml
from backend.collection import matching
from backend.collection.client import BASE, classify, load_plan
from backend.collection.entities import read
from backend.collection.paths import PLAN, rent_directory
from backend.collection.plans import plans
from backend.collection.resolution import trusted
from backend.collection.samples import enrich, intake, nearby, resolved
from backend.collection.storage import put


def prior_rows(city, scope):
    for name in scope.get("previous", []):
        with closing(sqlite3.connect((BASE / name).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            for row in db.execute("SELECT * FROM latest"):
                r = dict(row)
                if r["city"] != city or r["district"] not in scope["districts"]:
                    continue
                if r["rental_type"] not in ("entire", "shared"):
                    continue
                yield r


def canonical(row, batch):
    # Keep the original label and event time. Re-resolve identity against the same catalog for both waves.
    item = {k: row[k] for k in matching.FIELDS if k not in ("issuer", "review")}
    return dict(
        item,
        batch=batch,
        pricing_unit=row.get("pricing_unit", row["rental_type"]),
        page_digest=row.get("digest"),
    )


def load_geography(scope, folder, *, osm_only=False):
    plan = load_plan(Path(scope["base"]))
    plan.update(districts=scope["districts"], zones={})
    path = (folder / "classified-compounds.json").relative_to(BASE).as_posix()
    if osm_only:
        plan["catalogs"] = []
        plan["district_options"] = {
            d: {k: v for k, v in opts.items() if k not in ("aliases", "reviewed")}
            for d, opts in plan.get("district_options", {}).items()
        }
    elif "historical_meta" in scope:
        legacy = (folder / "legacy.json").relative_to(BASE).as_posix()
        plan["catalogs"] = [dict(source="lj2019", path=legacy)]
    else:
        # Avoid duplicate votes from the same OSM polygons in older point files.
        plan["catalogs"] = [p for p in plan["catalogs"] if not p["source"].startswith("osm")]
    plan["catalogs"].append(dict(source="osm", path=path))
    return plan


def residential_probes(city, folder):
    # Probe only actual named OSM residential features. These never enter the observation tables.
    result = []
    for p in read(folder / "classified-compounds.json"):
        name = p["name"]
        if (
            p.get("feature") != "residential"
            or len(re.findall(r"[\u4e00-\u9fff]", name)) < 2
            or classify(name, "residential") != "residential"
            or not 2 <= len(name) <= 50
            or re.search(
                r"IPA:|地块|用地|拟建|规划|动迁|拆迁|未建|部队|军队|空军|军营|营区|军区|经济适用|保障房|公租房|廉租|人才房|"
                r"养老|福利院|度假|旅游|工业|厂区|厂房|园区|社区$|号楼|[0-9]#|商业|写字|宿舍|宿管|[0-9]舍|办公|"
                r"商场|学校|大学|学院|中学|小学|校区|幼儿园|医院|工地|建设中|在建|别墅|酒店|车库|停车|[0-9]{7}|"
                r"村民|村委|村.{0,5}组|(?<![一二三四五六七八九十新东西南北])村$",
                name,
            )
        ):
            continue
        result.append(
            dict(
                city=city,
                district=p["district"],
                community_name=name,
                rental_type="entire",
                product="residential",
            )
        )
    return result


def area_review(row):
    area = float(row["area_sqm"])
    if row["rental_type"] == "shared":
        return not 5 <= area <= 60
    rooms = int(row["layout"][:-2])
    return not max(12, 10 * rooms) <= area <= max(200, 140 * rooms)


def screen_listings(active, previous, modes):
    """Keep questionable records in the audit table without using them to quote rent."""
    for row in active:
        enrich(row, previous)
        if len(modes[ml.identity(row)]) != 1:
            row["reason"] = "changed_mode"
        elif row["segment"] == "partial":
            row["reason"] = "unclear_room_basis"
        elif row["reason"] == "eligible" and area_review(row):
            row["reason"] = "area_review"
        elif row["reason"] == "eligible" and not 5 <= row["monthly_rent"] / row["area_sqm"] <= 500:
            row["reason"] = "unit_price_review"
        elif row["reason"] == "eligible" and not trusted(row):
            row["reason"] = "unlocated"
    # Identical platform, community, size and price but incompatible bedroom counts:
    # keep both IDs for review without asserting that either is a duplicate.
    conflicting = defaultdict(list)
    for row in active:
        if row["reason"] == "eligible" and row["rental_type"] == "entire":
            conflicting[row["source_id"], row["community_id"], row["area_sqm"], row["monthly_rent"]].append(
                row
            )
    for cluster in conflicting.values():
        if len({r["layout"] for r in cluster}) > 1:
            for row in cluster:
                row["reason"] = "layout_review"


def compile_city(city, scope, run, dest, *, current_only=False, osm_only=False):
    cfg = CityConfigRegistry.load()[city]
    folder = rent_directory() / city
    plan = load_geography(scope, folder, osm_only=osm_only)
    pages, events, attempts = intake(city, scope, BASE / "multi/pages" / run)
    prior = [] if current_only else [canonical(x, "prior") for x in prior_rows(city, scope)]
    new = [canonical(x, "new") for x in events]
    history = prior + new
    dates = sorted(local_day(parse_instant(r["observed_at"]), cfg) for r in history)
    if quarter(dates[0]) != quarter(dates[-1]) or (dates[-1] - dates[0]).days >= 14:
        raise ValueError("Select one observation window before rebuilding")
    previous = {ml.identity(r): r for r in prior}
    modes = defaultdict(set)
    for r in history:
        modes[ml.identity(r)].add((r["rental_type"], r["pricing_unit"]))
    active = [dict(r) for r in ml.latest(history)]
    probes = residential_probes(city, folder)
    geo = matching.match(active + probes, plan, cfg.rent_collection.catalog_match_max_m)
    screen_listings(active, previous, modes)
    candidates = [r for r in active if r["reason"] == "eligible"]
    anchors = read(Path("config/collection/catchment_centers.json"))["cities"][city]
    nearby(candidates, anchors, 3)  # Annotation only. No distance filter for ingestion.
    pairs, reps = resolved(candidates)
    seen = {r["community_id"] for r in active}
    observed = {r["community_id"] for r in reps}
    reference = {r["community_id"] for r in probes if r["reason"] == "eligible" and trusted(r)} - seen
    keep = observed | reference
    entities = [
        dict(r, has_rent=int(r["community_id"] in observed))
        for r in geo["entities"]
        if r["community_id"] in keep
    ]
    if len(entities) != len(keep):
        raise ValueError("Community identity mismatch")
    evidence = [v for v in geo["evidence"] if v["community_id"] in keep]
    metrics, sources = source_stats(scope, pages, new, previous, candidates)
    report = dict(
        city=city,
        run=run,
        from_day=str(dates[0]),
        to_day=str(dates[-1]),
        pages=len(pages),
        attempts=Counter(r["status"] for r in attempts),
        metrics=metrics,
        sources=sources,
        previous_ids=len(previous),
        observations=len(history),
        fresh_ids=len({ml.identity(r) for r in new} - previous.keys()),
        probe_names=len(probes),
        unmatched_boundary=read(folder / "boundaries.json")["missing_geometry"],
        **coverage_stats(active, candidates, reps, pairs, reference),
    )
    save_database(dest, history, active, reps, pairs, entities, evidence, pages)
    atomic_json(dest / "collection.json", report)
    print(
        f"{city}: {len(pages)} pages, {report['fresh_ids']} new IDs, {len(reps)} samples, "
        f"{len(observed)} observed communities, {len(reference)} unobserved residential areas",
        flush=True,
    )


def source_stats(scope, pages, new, previous, candidates):
    """Report the new collection separately from the historical observations."""
    metrics = Counter()
    for p in pages:
        metrics.update(p["metrics"])
    sources = {}
    for source in scope["sources"]:
        sampled = [r for r in new if r["source_id"] == source]
        sources[source] = dict(
            pages=sum(p["source"] == source for p in pages),
            events=len(sampled),
            distinct_ids=len({ml.identity(r) for r in sampled}),
            fresh_ids=len({ml.identity(r) for r in sampled} - previous.keys()),
            eligible_fresh=sum(r["source_id"] == source and r["new_id"] for r in candidates),
            layouts=Counter(r["layout"] for r in sampled if r["rental_type"] == "entire"),
            modes=Counter(r["rental_type"] for r in sampled),
        )

    return metrics, sources


def coverage_stats(active, candidates, reps, pairs, reference):
    """Count unique places and observations at each stage of the pipeline."""
    observed = {r["community_id"] for r in reps}
    cells = Counter((r["community_id"], r["segment"]) for r in reps)
    positions = {r["community_id"] for r in candidates if r["new_id"]}
    old_places = {r["community_id"] for r in candidates if not r["new_id"]}

    def segment_stats(rows):
        return {
            s: dict(
                samples=len(group),
                communities=len({x["community_id"] for x in group}),
                three=sum(n >= 3 for (cid, seg), n in cells.items() if seg == s),
                six=sum(n >= 6 for (cid, seg), n in cells.items() if seg == s),
            )
            for s, group in sorted(ml.group(rows, "segment").items())
        }

    return dict(
        active_ids=len(active),
        excluded=Counter(x["reason"] for x in active if x["reason"] != "eligible"),
        matched_ids=len(candidates),
        representatives=len(reps),
        communities=len(observed),
        osm_only=len(reference),
        unmatched_names=len({(r["district"], r["community_name"]) for r in active if not trusted(r)}),
        eligible_names=len({(r["district"], r["community_name"]) for r in candidates}),
        geolocated_ids=sum(trusted(r) for r in active),
        by_segment=segment_stats(reps),
        pairs=Counter(r["status"] for r in pairs),
        fresh_matched_ids=sum(r["new_id"] for r in candidates),
        new_communities=len(positions - old_places),
        over_3km=len({r["community_id"] for r in reps if r["distance_m"] > 3000}),
        over_3km_samples=sum(r["distance_m"] > 3000 for r in reps),
        matched_by_district=Counter(r["district"] for r in reps),
    )


def save_database(dest, history, active, reps, pairs, entities, evidence, pages):
    """Replace the local database only after the temporary copy passes SQLite checks."""
    dest.mkdir(parents=True, exist_ok=True)
    temp = dest / (uuid4().hex + ".building")
    with closing(sqlite3.connect(temp)) as db, db:
        ids = "city source_id source_listing_id"
        put(db, "observations", history, ids + " observed_at")
        for row in active:
            for field in ("nearest", "distance_m", "near_work", "near_campus"):
                row.setdefault(field, None)
        put(db, "latest", active, ids)
        put(db, "representatives", reps, ids)
        put(db, "pairs", pairs, "left_id right_id")
        put(db, "communities", entities, "community_id")
        put(db, "coordinate_sources", evidence, "community_id source origin")
        put(
            db,
            "pages",
            [
                {
                    k: p[k]
                    for k in (
                        "source",
                        "url",
                        "observed_at",
                        "digest",
                        "source_district",
                        "page",
                        "mode",
                        "metrics",
                        "search_form",
                    )
                }
                for p in pages
            ],
            "digest",
        )
        db.execute("CREATE INDEX market ON representatives(segment,district,community_id)")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
    temp.replace(dest / "research.db")


def main():
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument(
        "--current-only",
        action="store_true",
        help="Use the current list run without private historical snapshots.",
    )
    arg.add_argument(
        "--osm-only", action="store_true", help="Only use the OSM catalog and skip local alias/legacy files."
    )
    arg.add_argument("--run", default=yaml.safe_load(PLAN.read_text(encoding="utf-8-sig"))["run"])
    arg.add_argument("--city", choices=sorted(plans(PLAN)))
    arg.add_argument("--preview", action="store_true")
    args = arg.parse_args()
    if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", args.run):
        arg.error("Invalid run")
    for city, scope in plans(PLAN).items():
        if not args.city or city == args.city:
            dest = rent_directory() / city
            compile_city(
                city,
                scope,
                args.run,
                dest / "preview" if args.preview else dest,
                current_only=args.current_only,
                osm_only=args.osm_only,
            )


if __name__ == "__main__":
    main()
