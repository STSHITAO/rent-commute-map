"""Replay only public, fixed test locations on the already-running loopback service."""

import json
from time import perf_counter

import httpx

from backend.app.demo_data import DATA


def exercise(client, version, case):
    body = case["optimize"]
    assert body["release_id"] == version
    for work in body["workplaces"]:
        places = client.get(
            "/api/v1/places/search", params=dict(city=body["city"], q=work["name"], release_id=version)
        )
        assert "no-store" in places.headers["cache-control"]
        assert any(
            item["point"]["lat"] == work["lat"] and item["point"]["lng"] == work["lng"]
            for item in places.json()["items"]
        )
    started = perf_counter()
    result = client.post("/api/v1/optimize", json=body).raise_for_status().json()
    ms = round(1000 * (perf_counter() - started), 1)
    assert result["status"] == "OK" and result["metadata"]["release_id"] == version
    assert result["demo_coverage"]["feasible_count"] == result["metadata"]["feasible_count"]
    best = result["schemes"]["best_value"]
    house = best["community"]
    params = {
        key: body[key]
        for key in ("city", "rental_type", "price_type", "release_id", "min_samples", "price_mode")
        if key in body
    }
    params["layout"] = house["layout"]
    detail = client.get("/api/v1/communities/" + house["id"], params=params).raise_for_status().json()
    assert detail["independent_sample_count"] == house["independent_sample_count"]
    assert detail["method"] == house["method"] and detail["rent_median"] == house["rent_median"]
    works = {w["workplace_id"]: w for w in body["workplaces"]}
    traces = []
    for commute in best["commute_by_workplace"]:
        payload = dict(
            city=body["city"],
            release_id=version,
            community_id=house["id"],
            workplace=works[commute["workplace_id"]],
            route_id=commute["route_id"],
            max_home_walk_minutes=body["max_home_walk_minutes"],
        )
        route = client.post("/api/v1/routes/metro", json=payload).raise_for_status().json()
        for key in ("one_way_fare", "one_way_minutes"):
            assert route[key] == commute[key]
        traces.append(dict(payload=payload, route=route))
    if "route" in case:
        assert client.post("/api/v1/routes/metro", json=case["route"]).status_code == 200
    out = dict(
        city=body["city"],
        mode=body["mode_type"],
        feasible=result["metadata"]["feasible_count"],
        best=house["name"],
        rent=house["rent_median"],
        ms=ms,
    )
    print(out, flush=True)
    return dict(**out, request=body, scheme=best, traces=traces)


def main():
    examples = json.loads((DATA / "examples.json").read_text(encoding="utf8"))
    with httpx.Client(base_url="http://127.0.0.1:8765", trust_env=False, timeout=10) as client:
        health = client.get("/health").raise_for_status().json()
        assert health["ready"] and health["data_tier"] == "local-demo"
        version = health["release_id"]
        for url in ("/docs", "/api/v1/cities", "/api/v1/data/status"):
            assert client.get(url).is_success
        assert client.get("/openapi.json").json() == json.loads(
            (DATA / "openapi.json").read_text(encoding="utf8")
        )
        results = [exercise(client, version, e) for e in examples]
        wide = json.loads((DATA / "wide-api.json").read_text(encoding="utf8"))
        assert wide["release_id"] == version
        for test in wide["cases"]:
            body = test["request"]
            if test["response"]["status"] == "OK":
                item = exercise(client, version, dict(optimize=body))
                assert item["feasible"] == test["exhaustive_count"]
                results.append(item)
            else:
                actual = client.post("/api/v1/optimize", json=body).raise_for_status().json()
                assert actual["status"] == test["response"]["status"]
        for case in examples[:4]:
            body = case["optimize"]
            works = [dict(body["workplaces"][0], max_commute_minutes=1), *body["workplaces"][1:]]
            assert (
                client.post("/api/v1/optimize", json=dict(body, workplaces=works)).json()["status"]
                == "NO_FEASIBLE"
            )
            assert client.post("/api/v1/optimize", json=dict(body, release_id="other")).status_code == 409
        invalid = dict(examples[0]["optimize"])
        invalid["workplaces"] = [dict(invalid["workplaces"][0], name="test-private", coord_type="invalid")]
        reply = client.post("/api/v1/optimize", json=invalid)
        assert reply.status_code == 422 and "test-private" not in reply.text
        (DATA / "localhost-smoke.json").write_text(
            json.dumps(dict(version=version, examples=results), ensure_ascii=False, indent=2), encoding="utf8"
        )


if __name__ == "__main__":
    main()
