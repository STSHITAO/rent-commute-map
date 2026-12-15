"""Compute a two-stop catchment and optionally check its gaps against public rental lists."""

import argparse
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend.app.demo_data import DemoCatalog
from backend.app.schemas.demo import DemoRequest
from backend.collection import name_search as ns
from backend.collection.plans import plans
from backend.collection.target_quotes import include_quotes
from backend.collection.targeting import reachable, targets
from backend.scripts.wide_observations import compile_city


def station_request(city, args):
    workplaces = []
    for label, name, cap in (("A", args.a, args.cap_a), ("B", args.b, args.cap_b)):
        stations = [s.point for s in city.graph.stations if s.name == name]
        if len(stations) != 1:
            raise ValueError("Choose a unique station name for " + label)
        p = stations[0]
        workplaces.append(
            dict(
                workplace_id=label,
                name=name,
                lat=p.lat,
                lng=p.lng,
                coord_type="wgs84",
                max_commute_minutes=cap,
            )
        )
    return DemoRequest.model_validate(
        dict(
            city=args.city,
            mode_type="couple",
            commute_mode="metro",
            workplaces=workplaces,
            max_monthly_rent=args.budget,
            rental_type=args.mode,
            price_mode="community_mean",
            max_total_commute_minutes=args.total,
            max_home_walk_minutes=args.walk,
        )
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("city", "a", "b"):
        p.add_argument("--" + key, required=True)
    for key, default in (("cap-a", 45), ("cap-b", 45), ("total", None), ("walk", 15), ("budget", 3500)):
        p.add_argument("--" + key, type=float, default=default)
    p.add_argument("--mode", choices=["entire", "shared"], default="entire")
    p.add_argument("--count", type=int, default=36)
    p.add_argument("--extra", type=int, default=0, help="additional random unpriced controls")
    p.add_argument(
        "--collect", action="store_true", help="explicitly request public pages, otherwise use cache only"
    )
    p.add_argument("--source", action="append")
    p.add_argument(
        "--rebuild-base", type=Path, help="existing community sample plan for the pre-search ID comparison"
    )
    args = p.parse_args()
    providers = ns.sources(args.city, args.mode)
    selected = args.source or list(providers)
    if not set(selected) <= set(providers) or min(args.count, args.extra) < 0:
        p.error("Invalid provider or size")
    city = DemoCatalog().cities[args.city]
    body = station_request(city, args)
    if args.rebuild_base:
        import yaml

        run = yaml.safe_load(args.rebuild_base.read_text(encoding="utf-8"))["run"]
        compile_city(
            args.city, plans(args.rebuild_base)[args.city], run, ns.ROOT_DIR / "baseline" / args.city
        )
    results = reachable(city, body, [w.as_wgs84() for w in body.ordered_workplaces])
    rows = results.pop("items")
    print(results, flush=True)
    queue = list(targets(rows))
    sample = queue[: args.count]
    missing = [r for r in queue[args.count :] if r["baseline_n"] == 0]
    sample += random.Random(1215).sample(missing, min(len(missing), args.extra))

    def check(source):
        statuses = Counter()
        for row in sample:
            status = ns.lookup(city.cfg, args.mode, row, source, wait=True)
            statuses[status] += 1
            if status in ("failed", "busy"):
                break
        print(source, dict(statuses), flush=True)

    if args.collect and selected:
        with ThreadPoolExecutor(max_workers=len(selected)) as pool:
            list(pool.map(check, dict.fromkeys(selected)))
    include_quotes(city.cfg, args.mode, sample)
    for source in providers:
        print(
            source,
            "pages",
            sum(source in r.get("lookup", {}).get("checked", []) for r in sample),
            "matched",
            sum(source in r.get("lookup", {}).get("matched_sources", []) for r in sample),
        )
    done = [r for r in sample if "lookup" in r]
    print(
        "checked",
        len(done),
        "unpriced",
        sum(not r["baseline_n"] for r in done),
        "newly priced",
        sum(not r["baseline_n"] and r["n"] > 0 for r in done),
        "samples",
        sum(r["baseline_n"] for r in done),
        "->",
        sum(r["n"] for r in done),
    )
    if all(r["lookup"]["new_ids"] is not None for r in done):
        print("new eligible IDs", sum(r["lookup"]["new_ids"] for r in done))
    else:
        print("Incomplete ID baseline. Target-only results stay separate.")
    for floor in (1, 3, 6):
        before = sum(r["baseline_n"] >= floor and r["baseline_mean"] <= args.budget for r in rows)
        after = sum(
            r.get("n", r["baseline_n"]) >= floor and r.get("mean", r["baseline_mean"]) <= args.budget
            for r in rows
        )
        print("within budget, n >=", floor, before, "->", after)
    for row in done:
        if row["lookup"]["quoted_n"]:
            print(row["district"], row["name"], row["baseline_mean"], "->", row["mean"], "n =", row["n"])


if __name__ == "__main__":
    main()
