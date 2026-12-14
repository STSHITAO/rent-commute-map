"""Audit station reach, job/campus scenarios and the mini-program API against the same snapshot."""

import csv
import json
from collections import defaultdict

import numpy as np
from fastapi.testclient import TestClient

from backend.app.db.release_files import atomic_json
from backend.app.demo import app
from backend.app.demo_data import DATA, ROOT
from backend.app.services.geo import Point
from backend.collection.storage import export

from .check_city_demo import request_for, save, scenario


def scopes(city):
    groups = defaultdict(set)
    for pool, label in [(city.groups, "sample"), (city.area_groups, "area")]:
        for (layout, mode, _), rows in pool.items():
            for cid, row in rows.items():
                for key in (label, "combined"):
                    groups[key].add(cid)
                    groups[key + "_" + mode].add(cid)
                if label == "sample":
                    if mode == "entire" and int(layout[:-2]) > 2:
                        groups["large"].add(cid)
                    for n in (3, 6):
                        if row.independent_sample_count >= n:
                            groups[f"n{n}"].add(cid)
                            groups[f"n{n}_" + mode].add(cid)
    return groups


def coverage(city, anchors):
    cid = city.cfg.city_id
    groups = scopes(city)
    stations = city.graph.stations
    walks = city.routing.access
    keys = sorted(groups["combined"])
    assert set(keys) == set(city.points) and groups["sample"].isdisjoint(groups["area"])
    # The 15-minute criterion is an evaluation threshold, never a sampling rule.
    times = np.array([walks.walks(city.points[k], 15) for k in keys])
    on_foot = times <= 15
    exact = on_foot.copy()
    for i, j in zip(*np.where(on_foot)):
        if walks.uses_fallback(city.points[keys[i]], stations[j].station_id):
            exact[i, j] = False
    sampled = range(0, len(keys), 67)
    for i in sampled:
        p = city.points[keys[i]]
        original = walks._compute(p, 25)
        assert np.array_equal(original <= 25, times[i] <= 25)
        assert np.allclose(original[original <= 25], times[i, times[i] <= 25])
    selected, stats = {}, {}
    counts = {}
    for label, members in groups.items():
        mask = selected[label] = np.array([k in members for k in keys])
        counts[label] = on_foot[mask].sum(0)
        stats[label] = dict(
            communities=len(members),
            homes_walk15=int(on_foot[mask].any(1).sum()),
            stations=int((counts[label] > 0).sum()),
            network_only_stations=int(exact[mask].any(0).sum()),
            network_only_homes=int(exact[mask].any(1).sum()),
        )
    station_rows = [
        dict(station_id=s.station_id, name=s.name, **{k: int(v[j]) for k, v in counts.items()})
        for j, s in enumerate(stations)
    ]
    export(DATA / f"{cid}-station-coverage.csv", station_rows)
    # Independently minimize over all board and exit combinations for public workplaces.
    op = city.routing.operating
    rail = city.graph.minutes.copy()
    np.fill_diagonal(rail, np.inf)
    rail[(rail <= 0) | ~op[None, :] | ~op[:, None]] = np.inf
    access_times = np.where(on_foot, times, np.inf)
    results = []
    for a in anchors:
        dest = Point(lat=a["lat"], lng=a["lng"])
        if a["kind"] == "station":
            dest = next((s.point for s in stations if s.name == a["name"]), dest)
        exits = walks.work_walks(dest, 45)
        best = (rail + exits[None, :]).min(1) + city.routing.initial_wait
        feasible = (access_times + best[None, :]).min(1) <= 45
        results.append(
            dict(
                name=a["name"],
                category=a["category"],
                **{k: int((feasible & mask).sum()) for k, mask in selected.items()},
            )
        )
    export(DATA / f"{cid}-anchor-coverage.csv", results)
    for label in stats:
        stats[label]["reachable_anchors"] = sum(r[label] > 0 for r in results)
    historical = {}
    previous_file = ROOT / "data/local/wp4b/multi/campus-merged" / cid / "combined-rents.csv"
    if previous_file.is_file():
        with previous_file.open(encoding="utf-8-sig", newline="") as f:
            previous = list(csv.DictReader(f))
        for n in (1, 3):
            homes = {
                r["community_id"]
                for r in previous
                if int(r["n"]) >= n and r["segment"] in {"entire_1br", "entire_2br", "shared", "per_room"}
            }
            historical[f"n{n}"] = len(homes)
    return dict(
        stations=len(stations),
        anchors=len(results),
        compared_points=len(sampled),
        historical=historical,
        groups=stats,
        by_anchor=results,
    )


def main():
    config = ROOT / "config"
    anchors = json.loads((config / "collection/catchment_centers.json").read_text(encoding="utf8"))
    cases = json.loads((config / "city_demo_checks.json").read_text(encoding="utf8"))["cases"]
    with TestClient(app) as client:
        catalog = app.state.demo
        results = {}
        for name, city in catalog.cities.items():
            results[name] = coverage(city, anchors["cities"][name])
            print(name, {k: results[name]["groups"][k] for k in ("sample", "combined")}, flush=True)
        atomic_json(DATA / "wide-coverage.json", dict(release_id=catalog.release_id, cities=results))
        scenarios = []
        for i, case in enumerate(cases):
            base = request_for(client, case, catalog.release_id)
            del base["layout"], base["min_samples"]
            variants = [base]
            if i in (0, 2):
                variants += [
                    dict(base, price_mode="observed"),
                    dict(base, price_mode="area_only"),
                    dict(base, layout="3br", max_monthly_rent=case[4] * 2),
                ]
            for body in variants:
                trial = scenario(client, catalog, body)
                for item in trial["response"]["pareto"]["items"]:
                    c = item["community"]
                    assert c["layout"] != "any" and c["segment"].startswith("entire") == (
                        body["rental_type"] == "entire"
                    )
                scenarios.append(trial)
        save("wide-api.json", dict(release_id=catalog.release_id, cases=scenarios))
        save("wide-examples.json", [c["request"] for c in scenarios])
        print(
            "objectives",
            sum(r["objectives_checked"] for r in scenarios),
            "routes",
            sum(len(r["routes"]) for r in scenarios),
            flush=True,
        )


if __name__ == "__main__":
    main()
