"""One click can start from zero priced candidates and yield a new winning community."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("scipy")

from backend.collection import name_search as ns
from backend.tests import test_city_demo
from backend.tests.wp2_fixtures import CITY, point, request_body, workplace
from web_demo import server
from web_demo.auto_queue import Queue

city = test_city_demo.city


def test_automatic_quotation_is_used_by_solver_and_all_price_reads(city, tmp_path, monkeypatch):
    monkeypatch.setattr(ns, "ROOT_DIR", tmp_path)
    queue = Queue()
    monkeypatch.setattr(server, "queue", queue)
    home = replace(next(iter(city.groups.values()))["H"], name="明月花园", district="鼓楼区")
    city.groups = {}
    city.area_groups = {("1br", "entire", "listing"): {"H": home}}
    city.mean_groups = {}
    city.area_count = 1
    catalog = SimpleNamespace(release_id="fixture", cities={CITY: city})
    monkeypatch.setattr(server.app.state, "demo", catalog, raising=False)
    calls = []

    def mock_list(session, district, name):
        assert not session.trust_env
        calls.append((district, name))
        return [
            dict(
                community_name=name,
                district=district,
                source_listing_id=str(i + 1),
                listing_status="active",
                rental_type="entire",
                layout="2br",
                monthly_rent=p,
                area_sqm=70,
            )
            for i, p in enumerate([2100, 2700, 4200])
        ]

    monkeypatch.setattr(
        ns, "sources", lambda city, mode: {"njzl": dict(adapter="fake", seconds=4, product="residential")}
    )
    monkeypatch.setitem(ns.FETCHERS, "fake", mock_list)
    body = request_body(
        workplace("A", point(2.5)),
        workplace("B", point(5)),
        layout="any",
        price_mode="community_mean",
        min_samples=3,
        release_id="fixture",
        max_monthly_rent=3100,
    )
    base = "http://127.0.0.1:8787"
    start = "/preview/auto-prices"
    try:
        with closing(TestClient(server.app, base_url=base)) as c:

            def post(path):
                return c.post(path, json=body).raise_for_status().json()

            assert c.post(start, json=body).status_code == 403
            c.headers["origin"] = base
            assert post("/api/v1/optimize")["status"] == "INSUFFICIENT_DATA"
            assert not calls
            status = post(start)
            path = start + "/" + status["token"]
            deadline = monotonic() + 5
            while status["running"]:
                assert monotonic() < deadline
                sleep(0.01)
                status = post(path)
            assert status["revision"] == 1 and status["done"] == 1
            res = post("/api/v1/optimize")
            assert res["status"] == "OK"
            v = res["metadata"]["rent_version"]
            best = res["schemes"]["best_value"]["community"]
            assert (best["id"], best["rent_mean"], best["rent_median"]) == ("H", 3000, 2700)
            assert post("/preview/candidates?rent_version=" + v)[0]["community"] == best
            assert post("/preview/commute-prices?rent_version=" + v)["items"][0]["mean"] == 3000
            assert (
                c.get(
                    "/api/v1/communities/H",
                    params=dict(city=CITY, price_mode="community_mean", rent_version=v),
                ).json()["rent_mean"]
                == 3000
            )
            assert c.post("/preview/candidates?rent_version=wrong", json=body).status_code == 409
            assert post(start)["cached"] == 1 and calls == [("鼓楼区", "明月花园")]
            assert post(path + "/cancel") == {"running": False}
            assert c.post(path, json=body).status_code == 410
            assert not city.mean_groups
    finally:
        queue.close()
