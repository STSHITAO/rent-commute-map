"""Test the demo API using real inputs and independent enumeration on the same matrices."""

import json
from dataclasses import replace
from itertools import groupby
from math import isclose, isfinite
from statistics import mean
from time import perf_counter

import numpy as np
from fastapi.testclient import TestClient

from backend.app.demo import DemoRequest, app
from backend.app.demo_data import DATA, ROOT
from backend.app.demo_graph import run_minutes


def exhaustive(city, body):
    req = DemoRequest(**body)
    graph, access, cfg = city.graph, city.routing.access, city.cfg
    destinations = [
        (w, access.work_walks(w.as_wgs84(), w.max_commute_minutes)) for w in req.ordered_workplaces
    ]
    feasible = []
    pool = city.area_groups if req.price_mode == "area_only" else city.groups
    # Independent of the API's selector. Enumerate, then take the minimum for each shared location.
    choices = {}
    for key, cells in pool.items():
        if key[1:] != (req.rental_type, req.price_type) or req.layout not in ("any", key[0]):
            continue
        for h in cells.values():
            if h.independent_sample_count < (req.min_samples or 0):
                continue
            if req.price_mode == "observed":
                h = replace(h, rent=city.info[key, h.id]["observed_rent_median"])
            if h.rent <= req.max_monthly_rent and (h.id not in choices or h.rent < choices[h.id].rent):
                choices[h.id] = h
    for h in choices.values():
        walks = access.walks(h.point, req.max_home_walk_minutes)
        times, cash, cost = [], h.rent, 0
        for work, exits in destinations:
            best = (float("inf"), float("inf"))
            for board in np.flatnonzero(walks <= req.max_home_walk_minutes):
                for j, last in enumerate(exits):
                    if board == j:
                        continue
                    t = walks[board] + cfg.metro_build.initial_wait_minutes + graph.minutes[board, j] + last
                    if not isfinite(t) or t > work.max_commute_minutes or t > best[0]:
                        continue
                    m = graph.meters[board, j]
                    fare = next((fen / 100 for limit, fen in cfg.fare.tiers if m <= limit), None)
                    if fare is None:
                        tail = cfg.fare.tail
                        fare = (
                            cfg.fare.tiers[-1][1] + np.ceil((m - tail.after_m) / tail.step_m) * tail.add_fen
                        ) / 100
                    best = min(best, (t, fare))
            if not isfinite(best[0]):
                break
            times.append(best[0])
            cash += best[1] * 2 * work.commuting_days_per_month
            cost += (2 * work.commuting_days_per_month * best[0] / 60) * work.time_value_yuan_per_hour
        if len(times) != len(destinations):
            continue
        total = sum(times)
        if req.max_total_commute_minutes is not None and total > req.max_total_commute_minutes:
            continue
        feasible.append((h.rent, total, cash, h.id, max(times) - min(times), cash + cost))
    if not feasible:
        return 0, {}
    keys = dict(lowest_rent=(0, 1, 2, 3), shortest_commute=(1, 0, 2, 3), best_value=(5, 1, 0, 3))
    if len(destinations) == 2:
        keys["most_balanced"] = (4, 1, 0, 3)
    return len(feasible), {
        name: min(feasible, key=lambda r: tuple(r[k] for k in cols)) for name, cols in keys.items()
    }


def request_for(client, case, version):
    city, queries, layout, rental, budget, limit, total = case
    workplaces = []
    for i, q in enumerate(queries):
        query = dict(city=city, q=q, release_id=version)
        response = client.get("/api/v1/places/search", params=query)
        assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
        place = response.json()["items"][0]
        p = place["point"]
        workplaces.append(
            dict(
                workplace_id="AB"[i],
                name=place["name"],
                lat=p["lat"],
                lng=p["lng"],
                coord_type="wgs84",
                max_commute_minutes=limit,
                commuting_days_per_month=22,
                time_value_yuan_per_hour=30,
            )
        )
    return dict(
        release_id=version,
        city=city,
        mode_type="single" if len(queries) == 1 else "couple",
        commute_mode="metro",
        workplaces=workplaces,
        layout=layout,
        rental_type=rental,
        price_type="listing",
        max_monthly_rent=budget,
        max_home_walk_minutes=15,
        max_total_commute_minutes=total,
        min_samples=3,
    )


def replay(client, body, scheme, cache):
    home = scheme["community"]
    params = {
        k: body[k]
        for k in ("city", "rental_type", "price_type", "release_id", "price_mode", "min_samples")
        if k in body
    }
    params["layout"] = home["layout"]
    detail = client.get("/api/v1/communities/" + home["id"], params=params)
    assert detail.status_code == 200 and detail.json()["rent_median"] == home["rent_median"]
    assert detail.json()["point"] == home["point"]
    assert detail.json()["method"] == home["method"] and detail.json()["layout"] != "any"
    assert (home["observed_rent_median"] is None) == (body.get("price_mode") == "area_only")
    for workplace, commute in zip(body["workplaces"], scheme["commute_by_workplace"], strict=True):
        if commute["route_id"] not in cache:
            payload = dict(
                city=body["city"],
                community_id=home["id"],
                workplace=workplace,
                release_id=body["release_id"],
                route_id=commute["route_id"],
                max_home_walk_minutes=body["max_home_walk_minutes"],
            )
            result = client.post("/api/v1/routes/metro", json=payload)
            assert result.status_code == 200, result.text[:240]
            cache[commute["route_id"]] = dict(request=payload, response=result.json())
        data = cache[commute["route_id"]]["response"]
        assert data["status"] == "ok" and data["fare_status"] == "estimated"
        assert commute["one_way_minutes"] == data["one_way_minutes"] <= workplace["max_commute_minutes"]
        assert commute["one_way_fare"] == data["one_way_fare"]
        assert commute["monthly_fare"] == 2 * workplace["commuting_days_per_month"] * data["one_way_fare"]
        segments = data["segments"]
        assert isclose(sum(s["minutes"] for s in segments), commute["one_way_minutes"])
        assert segments[0]["kind"] == "home_walk" and segments[0]["minutes"] <= body["max_home_walk_minutes"]
        assert segments[-1]["kind"] == "work_walk" and segments[1]["kind"] == "initial_wait"
        for a, b in zip(segments, segments[1:]):
            assert a["to_station_id"] == b["from_station_id"]
            if a["kind"] == "transfer":
                assert isclose(a["minutes"], a["walk_minutes"] + a["wait_minutes"])
            if a["kind"] == b["kind"] == "ride":
                assert a["service_pattern_id"] == b["service_pattern_id"]


def scenario(client, catalog, body):
    started = perf_counter()
    response = client.post("/api/v1/optimize", json=body)
    elapsed = round(1000 * (perf_counter() - started), 1)
    assert response.status_code == 200, response.text[:240]
    result = response.json()
    count, winners = exhaustive(catalog.cities[body["city"]], body)
    if not result["metadata"]:
        assert not count and result["status"] == "INSUFFICIENT_DATA"
    else:
        assert result["metadata"]["feasible_count"] == count
        assert result["metadata"]["optimality_scope"] == "demo_subset"
        assert result["status"] == ("OK" if count else "NO_FEASIBLE")
    assert result["demo_coverage"]["feasible_count"] == count
    assert {k for k, s in result["schemes"].items() if s} == set(winners)
    cache = {}
    for name, winner in winners.items():
        scheme = result["schemes"][name]
        assert winner[3] == scheme["community"]["id"]
        assert isclose(winner[1], scheme["total_commute_minutes"])
        assert isclose(winner[2], scheme["monthly_cash_cost"])
        assert isclose(winner[5], scheme["generalized_monthly_cost"])
        replay(client, body, scheme, cache)
    print(
        body["city"],
        [w["name"] for w in body["workplaces"]],
        body.get("min_samples"),
        result["status"],
        count,
        "API ms",
        elapsed,
        flush=True,
    )
    return dict(
        request=body,
        response=result,
        routes=list(cache.values()),
        exhaustive_count=count,
        objectives_checked=len(winners),
        optimize_ms=elapsed,
    )


def station_checks(catalog, spec):
    config = json.loads((ROOT / "config/city_demo.json").read_text(encoding="utf8"))
    checks, fares = [], []
    for city, line, origin, dest, reference in spec["rail"]:
        c = catalog.cities[city]
        options = config["cities"][city]
        samples = options["line_time_samples"][line]
        routes = json.loads((DATA / (city + "-lines.json")).read_text(encoding="utf8"))
        meters = json.loads((DATA / (city + "-meters.json")).read_text(encoding="utf8"))
        routes = [r for r in routes if r["pattern"] not in options["exclude_patterns"]]
        base = run_minutes(routes, meters, c.cfg.metro_build, line, origin, dest)

        def span(a, b):
            for r in routes:
                if r["line"] != line:
                    continue
                names = [s["name"] for s in r["stops"]]
                if a in names and b in names and names.index(a) < names.index(b):
                    part = names[names.index(a) : names.index(b) + 1]
                    return {frozenset(pair) for pair in zip(part, part[1:])}
            raise ValueError("Invalid test section")

        assert not any(span(origin, dest) & span(a, b) for a, b, _ in samples["runs"])
        checks.append(
            dict(
                city=city,
                line=line,
                origin=origin,
                destination=dest,
                reference_min=reference,
                before=round(base, 3),
                after=round(base * c.graph.factors[line], 3),
                source=samples["source"],
            )
        )
    for city, a, b, fare, expected_lines, source in spec["fares"]:
        g = catalog.cities[city].graph
        ids = {s.name: s.station_id for s in g.stations}
        x, y = ids[a], ids[b]
        minutes = g.minutes[g.index[x], g.index[y]]
        ((scope, path),) = g.paths(x, y, minutes)
        seq = [k for k, _ in groupby(g.states[e.from_state_id].line_id for e in path if e.kind == "ride")]
        estimate = g.lookup_fare(x, y, scope).fare_fen / 100
        fares.append(
            dict(
                city=city,
                origin=a,
                destination=b,
                reference=fare,
                estimate=estimate,
                lines=seq,
                expected_lines=expected_lines,
                source=source,
            )
        )
    return dict(
        rail=checks,
        fares=fares,
        fare_matches=sum(r["reference"] == r["estimate"] for r in fares),
        line_matches=sum(r["lines"] == r["expected_lines"] for r in fares),
        mae={k: round(mean(abs(r[k] - r["reference_min"]) for r in checks), 3) for k in ("before", "after")},
    )


def save(name, data):
    (DATA / name).write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf8")


def main():
    spec = json.loads((ROOT / "config/city_demo_checks.json").read_text(encoding="utf8"))
    with TestClient(app) as client:
        catalog = app.state.demo
        status = client.get("/api/v1/data/status").json()
        assert status["release_id"] == catalog.release_id
        assert client.get("/health").json()["production_ready"] is False
        cities = client.get("/api/v1/cities").json()["cities"]
        assert set(catalog.cities) == {item["city"] for item in cities}
        for city in cities:
            heat = client.get("/api/v1/cities/" + city["city"] + "/heatmap").json()
            assert heat["coarse_heatmap"] and heat["station_heatmap"]
        checks = station_checks(catalog, spec)
        print(checks["mae"], "fare/line matches", checks["fare_matches"], checks["line_matches"], flush=True)
        cases = []
        for i, case in enumerate(spec["cases"]):
            req = request_for(client, case, catalog.release_id)
            cases.append(scenario(client, catalog, req))
            if i < 4:
                cases.append(scenario(client, catalog, dict(req, min_samples=6)))
        print(
            "checked",
            sum(c["objectives_checked"] for c in cases),
            "objectives",
            sum(len(c["routes"]) for c in cases),
            "replays",
        )
        for row in cases:
            for suggestion in (row["response"]["diagnostics"] or {}).get("alternatives", []):
                new = json.loads(json.dumps(row["request"]))
                for change in suggestion["changes"]:
                    if change["field"] == "person_time":
                        work = next(
                            w for w in new["workplaces"] if w["workplace_id"] == change["workplace_id"]
                        )
                        work["max_commute_minutes"] = change["new_value"]
                    else:
                        field = {
                            "budget": "max_monthly_rent",
                            "total_time": "max_total_commute_minutes",
                            "home_walk": "max_home_walk_minutes",
                        }[change["field"]]
                        new[field] = change["new_value"]
                check = client.post("/api/v1/optimize", json=new).json()
                assert (
                    check["status"] == "OK"
                    and check["metadata"]["feasible_count"] == suggestion["newly_feasible_count"]
                )
        save("api-validation.json", dict(status=status, checks=checks, cases=cases))
        save("openapi.json", client.get("/openapi.json").json())
        save(
            "examples.json",
            [
                dict(optimize=case["request"], route=case["routes"][0]["request"])
                for case in cases
                if case["routes"] and case["request"]["min_samples"] == 3
            ],
        )


if __name__ == "__main__":
    main()
