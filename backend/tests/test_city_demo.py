"""Small offline checks for demo-only behavior, independent of the two local study folders."""

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("scipy")

from backend.app.demo import create_demo_app
from backend.app.demo_data import DemoCity, workplace_index
from backend.app.demo_graph import DemoGraph, DemoProvider
from backend.app.demo_walk import DemoWalks
from backend.app.engine.interfaces import FareQuote
from backend.tests.wp2_fixtures import CITY, city_config, home, point, request_body, workplace


def graph(separate=False):
    def stop(name, km):
        p = point(km)
        return dict(name=name, lat=p.lat, lng=p.lng, osm="n:" + name)

    a, x, b = stop("A", 0), stop("X", 2.5), stop("B", 5)
    lines = [
        dict(pattern="u", line="1", direction="X", loop=False, stops=[a, x]),
        dict(pattern="v", line="2", direction="B", loop=False, stops=[x, b]),
    ]
    options = dict(exclude_patterns=[], exclude_transfers=["X"] if separate else [])
    return DemoGraph(city_config(), lines, {"u": [2500], "v": [2500]}, options, 2.5)


def test_directed_transfer_and_fare_isolation():
    g = graph()
    ids = {s.name: s.station_id for s in g.stations}
    a, b = ids["A"], ids["B"]
    i, j = g.index[a], g.index[b]
    assert not np.isfinite(g.minutes[j, i])
    assert g.meters[i, j] == 5000
    quote = g.lookup_fare(a, b, g.scope)
    assert quote.status == "estimated" and quote.fare_fen == 300
    assert g.lookup_fare(b, a, g.scope) == FareQuote()
    assert g.lookup_fare(a, b, "unknown") == FareQuote()
    with pytest.raises(ValueError):
        FareQuote(300, "estimated")
    ((_, path),) = g.paths(a, b, g.minutes[i, j])
    assert [e.kind for e in path] == ["ride", "transfer", "ride"]
    assert path[1].minutes == 2.5 + g.cfg.metro_build.initial_wait_minutes
    split = graph(True)
    i, j = [next(i for i, s in enumerate(split.stations) if s.name == name) for name in ("A", "B")]
    assert np.isinf(split.minutes[i, j]) and np.isinf(split.meters[i, j])


@pytest.fixture
def city(tmp_path):
    d = DemoCity.__new__(DemoCity)
    g = d.graph = graph()
    d.cfg = g.cfg
    d.rent_version = "local"
    d.traffic = dict(
        metro_version="one", places_version="places", fare_version="tickets", access_version="walking"
    )
    d.station_names = {s.station_id: s.name for s in g.stations}
    h = replace(home("H", 2000, point(0.1)), confidence="low_sample", independent_sample_count=3)
    d.points = {h.id: h.point}
    key = ("2br", "entire", "listing")
    d.groups = {key: {h.id: h}}
    d.info = {
        (key, h.id): dict(segment="entire_2br", source_count=1, source_families=1, coordinate_source="osm")
    }
    path = tmp_path / "walk.npz"
    points = [point(i / 50) for i in range(251)]
    np.savez(
        path,
        lat=[p.lat for p in points],
        lng=[p.lng for p in points],
        src=np.arange(250),
        dst=np.arange(1, 251),
        meters=np.full(250, 20.0),
    )
    gates = [dict(node=10, area="A", lat=point(0.04).lat, lng=point(0.04).lng, ref="2")]
    walks = DemoWalks(d.cfg, g, path, 180, d.points.values(), gates)
    d.routing = DemoProvider(g, walks, "one")
    campus = dict(name="B", kind="university", osm="way/42", lat=point(4).lat, lng=point(4).lng)
    d.places = workplace_index(d.cfg, g, [campus], [], {})
    return d


def test_workplace_distinction_and_access_model(city):
    assert city.search("Ｂ", 1)[0]["type"] == "university"
    assert city.search("B地铁站", 1)[0]["type"] == "metro_station"
    assert city.graph.stats["stations_with_entrances"] == 1
    assert city.routing.access.walk_hint(point(0), point(0.1)) == pytest.approx(100 / 75)
    p = point(1, lat=30.1)
    assert city.routing.access.uses_fallback(p, city.graph.stations[0].station_id)
    assert city.routing.access.walk_hint(point(0), p) is None


def test_real_wire_shapes_versions_replay_and_constraints(city):
    catalog = SimpleNamespace(release_id="fixture", cities={CITY: city})
    with TestClient(create_demo_app(lambda: catalog)) as client:
        body = request_body(workplace("A", point(2.5)), workplace("B", point(5)), release_id="fixture")
        endpoint = "/api/v1/optimize"
        response = client.post(endpoint, json=body)
        result = response.json()
        assert response.status_code == 200 and result["status"] == "OK"
        assert result["metadata"]["optimality_scope"] == "demo_subset"
        assert "no-store" in response.headers["Cache-Control"]
        assert result["demo_coverage"]["feasible_count"] == 1
        assert result["schemes"]["most_balanced"]["community"]["confidence"] == "low_sample"
        best = result["schemes"]["best_value"]
        assert best["monthly_cash_cost"] == 2000 + 44 * (2 + 3)
        item = best["commute_by_workplace"][1]
        req = dict(
            city=CITY,
            community_id="H",
            workplace=body["workplaces"][1],
            release_id="fixture",
            route_id=item["route_id"],
        )
        route = client.post("/api/v1/routes/metro", json=req).json()
        assert route["one_way_minutes"] == item["one_way_minutes"]
        assert route["transfer_count"] == 1 and route["access"]["home"]["entrance_ref"] == "2"
        assert route["one_way_fare"] == 3 and route["estimated_billing_m"] == 5000
        assert client.post("/api/v1/routes/metro", json=dict(req, route_id="bad")).status_code == 409
        assert client.post(endpoint, json=dict(body, release_id="bad")).status_code == 409
        for field in (dict(min_samples=6), dict(rental_type="shared"), dict(price_type="transaction")):
            assert client.post(endpoint, json=dict(body, **field)).json()["status"] == "INSUFFICIENT_DATA"
        for field in (dict(max_monthly_rent=1999), dict(max_total_commute_minutes=1)):
            assert client.post(endpoint, json=dict(body, **field)).json()["status"] == "NO_FEASIBLE"
        invalid = client.post(endpoint, json=dict(body, candidates=[{"name": "private-location"}]))
        assert invalid.status_code == 422 and "private-location" not in invalid.text
        outside = request_body(workplace("A", point(0, 34)))
        assert client.post(endpoint, json=outside).json()["status"] == "OUTSIDE_SERVICE_AREA"
        assert point(5) not in city.routing.access.by_point


def test_any_housing_and_reference_only(city):
    base = city.groups["2br", "entire", "listing"]["H"]
    unit = ("3br", "entire", "listing")
    city.groups[unit] = {"H": replace(base, rent=1800, independent_sample_count=1)}
    city.info[unit, "H"] = dict(
        segment="entire_3br",
        source_count=1,
        source_families=1,
        coordinate_source="osm",
        method="shrunk",
        observed_rent_median=1700,
        neighbors=6,
        support_n=9,
    )
    shared = ("1br", "shared", "listing")
    city.groups[shared] = {"H": replace(base, rent=900)}
    city.info[shared, "H"] = dict(
        segment="per_room", source_count=1, source_families=1, coordinate_source="osm"
    )
    city.area_groups = {unit: {"R": replace(base, id="R", rent=1600, independent_sample_count=0)}}
    city.info[unit, "R"] = dict(
        segment="entire_3br",
        source_count=0,
        source_families=0,
        coordinate_source="osm",
        method="area_reference",
        observed_rent_median=None,
        neighbors=5,
        support_n=10,
    )
    city.points["R"] = base.point
    city.routing.access.prime()
    assert np.allclose(
        city.routing.access.walks(base.point, 15), city.routing.access._compute(base.point, 25)
    )
    body = request_body(workplace("A", point(2.5)))
    del body["layout"]
    catalog = SimpleNamespace(release_id="test", cities={CITY: city})
    with TestClient(create_demo_app(lambda: catalog)) as client:

        def solve(**options):
            result = client.post("/api/v1/optimize", json=dict(body, **options)).json()
            best = result["schemes"]["lowest_rent"]["community"]
            assert result["metadata"]["layout"] == options.get("layout", "any")
            assert result["demo_coverage"]["eligible_cells"] == 1
            assert best["layout"] != "any"
            assert result["pareto"]["items"][0]["community"]["method"] == best["method"]
            return best

        assert solve()["rent_median"] == 1800
        assert solve(min_samples=3)["layout"] == "2br"
        endpoint = "/api/v1/communities/H"
        detail = client.get(endpoint, params={"city": CITY, "min_samples": "3"})
        assert detail.status_code == 200 and detail.json()["layout"] == "2br"
        assert client.get(endpoint, params={"city": CITY, "min_samples": "2"}).status_code == 422
        assert (
            client.get(endpoint, params={"city": CITY, "price_mode": "observed"}).json()["rent_median"]
            == 1700
        )
        assert solve(layout="3br")["observed_rent_median"] == 1700
        assert solve(price_mode="observed")["rent_median"] == 1700
        assert solve(rental_type="shared")["rent_median"] == 900
        ref = solve(price_mode="area_only")
        assert ref["confidence"] == "area_reference" and ref["observed_rent_median"] is None
        assert ref["id"] == "R" and ref["independent_sample_count"] == 0
        for opts in (dict(layout="0br"), dict(price_mode="area_only", min_samples=3), dict(min_samples=0)):
            assert client.post("/api/v1/optimize", json=dict(body, **opts)).status_code == 422
