"""Compute local monthly asking-rent means. One row per community and rental product."""

import argparse
import re
import sqlite3
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

import yaml

from backend.app.db.raw_store import ROOT
from backend.app.db.release_files import atomic_json
from backend.collection.client import BASE
from backend.collection.entities import read
from backend.collection.linkage import quantiles
from backend.collection.plans import plans
from backend.collection.storage import export, put
from backend.scripts.catchment_collect import run_source
from backend.scripts.wide_observations import compile_city


def community_means(rows, *, located=True):
    # Pool samples themselves. Neither an average of layouts nor an average of platform averages.
    groups = defaultdict(list)
    for row in rows:
        if row["listing_status"] != "active" or row["rental_type"] not in ("entire", "shared"):
            continue
        if row["rental_type"] == "shared" and row["segment"] not in {"per_room", "shared"}:
            continue
        if row["reason"] != ("eligible" if located else "unlocated"):
            continue
        label = row["community_id"] if located else row["community_name"]
        groups[row["city"], row["district"], label, row["rental_type"]].append(row)
    result = []
    for (city, district, key, mode), group in sorted(groups.items()):
        r = group[0]
        if located and len({(x["lat"], x["lng"]) for x in group}) != 1:
            raise ValueError("Inconsistent location")
        values = [x["monthly_rent"] for x in group]
        q1, mid, q3 = quantiles(values)
        area = quantiles([x["area_sqm"] for x in group]) if mode == "entire" else [None] * 3
        result.append(
            dict(
                city=city,
                district=district,
                name=r["name"] if located else key,
                rental_type=mode,
                unit="元/套/月" if mode == "entire" else "元/间/月",
                mean_rent=round(mean(values), 2),
                n=len(values),
                median=mid,
                p25=q1,
                p75=q3,
                basis="name_only" if not located else "thin" if len(group) < 6 else "sample",
                source_count=len({x["source_id"] for x in group}),
                families=len({x["family"] for x in group}),
                sources=",".join(sorted({x["source_id"] for x in group})),
                start=min(x["observed_at"] for x in group),
                end=max(x["observed_at"] for x in group),
                area_p25=area[0],
                area_median=area[1],
                area_p75=area[2],
                community_id=key if located else None,
                lat=r["lat"] if located else None,
                lng=r["lng"] if located else None,
                coordinate_source=r["coordinate_source"] if located else None,
                method="community_mean",
                segment="community_" + mode,
            )
        )
    return result


def collect(cities, run):
    tasks = [(city, scope, s, run) for city, scope in cities.items() for s in scope["sources"]]
    if len(set(t[2] for t in tasks)) != len(tasks):
        raise ValueError("Use a separate run per source site")
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = [pool.submit(run_source, *task) for task in tasks]
        for task, future in zip(tasks, pending):
            if not future.result():
                print(task[2], "stopped early, using successfully verified pages only")


def summarize(folder, scope):
    with closing(sqlite3.connect((folder / "research.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        quotes = community_means(db.execute("SELECT * FROM representatives"))
        pending = community_means(
            db.execute("""
            SELECT * FROM latest WHERE reason='unlocated'
            AND community_id NOT IN (SELECT community_id FROM representatives)
        """),
            located=False,
        )
    report = read(folder / "collection.json")
    prior = set()
    for path in scope.get("previous", []):
        with closing(sqlite3.connect((BASE / path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            prior.update(x[0] for x in db.execute("SELECT DISTINCT community_id FROM representatives"))
    ids = {x["community_id"] for x in quotes}
    report["new_vs_previous"] = len(ids - prior)
    report["not_retained"] = len(prior - ids)
    report["name_only_groups"] = len(pending)
    report["products"] = {}
    for mode in ("entire", "shared"):
        rows = [x for x in quotes if x["rental_type"] == mode]
        report["products"][mode] = dict(
            communities=len(rows),
            samples=sum(x["n"] for x in rows),
            six=sum(x["n"] >= 6 for x in rows),
            three=sum(x["n"] >= 3 for x in rows),
            multiple_families=sum(x["families"] > 1 for x in rows),
        )
    if not quotes or sum(x["n"] for x in quotes) != report["representatives"]:
        raise ValueError("Unbalanced community aggregates")
    return quotes, pending, report


def save(dest, quotes, pending, report):
    dest.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest) as temp:
        folder = Path(temp)
        with closing(sqlite3.connect(folder / "community.db")) as db, db:
            put(db, "community_rents", quotes, "city community_id rental_type")
            put(db, "unlocated", pending, "city district name rental_type")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("community database integrity error")
        export(folder / "community-rents.csv", quotes)
        export(folder / "unlocated.csv", pending)
        atomic_json(folder / "summary.json", report)
        for p in folder.iterdir():
            p.replace(dest / p.name)


def build(city, scope, run, dest):
    dest.mkdir(parents=True, exist_ok=True)
    # Reuse the audited listing pipeline, do not emit listing IDs or raw records in the deliverable.
    with TemporaryDirectory(dir=dest) as scratch:
        compile_city(city, scope, run, Path(scratch))
        quotes, pending, report = summarize(Path(scratch), scope)
    save(dest, quotes, pending, report)
    print(city, report["products"], "name-only groups", len(pending), flush=True)


def activate(city, dest):
    """Check the aggregate before copying it into the local Demo. No production pointer changes."""
    from backend.app.config.city_config import CityConfigRegistry
    from backend.app.demo_data import DATA, load_rents

    cfg = CityConfigRegistry.load()[city]
    src = dest / "community-rents.csv"
    load_rents(src, cfg, averages=True)
    DATA.mkdir(parents=True, exist_ok=True)
    target = DATA / f"{city}-means.csv"
    with TemporaryDirectory(dir=DATA) as tmp:
        pending = Path(tmp) / target.name
        pending.write_bytes(src.read_bytes())
        pending.replace(target)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--plan", type=Path, default=ROOT / "config/collection/community_extension.yaml")
    p.add_argument("--city")
    p.add_argument("--run")
    p.add_argument(
        "--activate-local", action="store_true", help="Install the aggregate for the next local Demo startup"
    )
    p.add_argument(
        "--fetch", action="store_true", help="Append only uncached public list pages for the chosen run"
    )
    a = p.parse_args()
    run = a.run or yaml.safe_load(a.plan.read_text(encoding="utf-8-sig"))["run"]
    if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", run):
        p.error("invalid run")
    cities = plans(a.plan)
    if a.city:
        cities = {a.city: cities[a.city]}
    if a.fetch:
        collect(cities, run)
    for city, scope in cities.items():
        dest = BASE / "community" / run / city
        build(city, scope, run, dest)
        if a.activate_local:
            activate(city, dest)


if __name__ == "__main__":
    main()
