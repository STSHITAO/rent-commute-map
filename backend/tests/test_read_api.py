import hashlib
import json
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.release_reader import LocalReleaseSource, ReleaseUnavailable
from backend.app.main import create_app
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.build_metro_graph import build_access, build_places, write_artifact
from backend.tests.wp2_fixtures import CITY, TODAY, city_config, home, point, request_body, workplace
from backend.tests.wp3_fixtures import minimal_topology


def publish(root, release_id, rent, *, observed_to="2026-12-08"):
    directory = root / "releases" / release_id
    directory.mkdir(parents=True)
    text = (Path(__file__).parents[2] / "docs" / "TECH_SPEC.md").read_text(encoding="utf-8")
    _, ddl = re.findall(r"```sql\n(.*?)\n```", text, flags=re.S)
    candidate = home("community", rent, point())
    missing = home("missing", rent, point(-6))
    version = f"rent-{release_id}"
    db_path = directory / "rent_map.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO communities VALUES(?,?,?,?,?,?,?,?,?,?)", (
            CITY, candidate.id, candidate.name, "浦区", "测试街道", candidate.point.lat, candidate.point.lng,
            candidate.h3_cell, "unused", "c3",
        ))
        db.execute("INSERT INTO community_rent_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            CITY, candidate.id, "2br", "entire", "listing", version, observed_to, observed_to,
            rent - 100, rent, rent + 100, 6, 50, 70, "qualified", '["approved-local"]',
        ))
        for row, coverage in ((candidate, "qualified"), (missing, "missing")):
            db.execute("INSERT INTO coarse_grid_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                CITY, "2br", "entire", "listing", version, row.h3_cell,
                rent - 100, rent, rent + 100, 6, 1, coverage,
            ))
        db.execute("INSERT INTO coarse_station_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            CITY, "2br", "entire", "listing", version, "m3", "n:1", None, None, None, 0, 0, "missing",
        ))
    metro = minimal_topology()
    public = [
        {"place_id": "public-a", "name": "中心广场", "aliases": ["Central Mall"], "district": "A", "type": "business",
         "point": asdict(point())},
        {"place_id": "public-b", "name": "中心广场", "aliases": ["Central Plaza"], "district": "B", "type": "poi",
         "point": asdict(point(.3))},
    ]
    config = city_config()
    places = build_places(config, metro, public, "p3")
    fare_row = {
        "board_station_id": "n:1", "alight_station_id": "n:2", "fare_scope_id": "test_scope",
        "evidence_type": "operator_station_pair", "fare_fen": 450, "evidence_id": "approved-fare-fixture",
    }
    fare = build_fares(config, ["n:1", "n:2"], {"schema_version": 1, "city": CITY, "station_pairs": [fare_row]}, "f3")
    catalog = {"city": CITY, "catalog_version": "c3", "communities": [
        {"community_id": candidate.id, "point": asdict(candidate.point)},
    ]}
    access = build_access(config, metro, catalog, "a3", "wm3")
    for name, data in {"metro": metro, "fare": fare, "access": access, "places": places}.items():
        write_artifact(directory / f"{name}.json", data)
    artifacts = {
        path.name: {"size_bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in directory.iterdir()
    }
    manifest = {
        "schema_version": 1, "release_id": release_id, "algorithm_version": "wp3", "artifacts": artifacts,
        "traffic": {CITY: {
            "metro_version": "m3", "fare_version": "f3", "access_version": "a3", "places_version": "p3",
            **{f"{kind}_path": f"{kind}.json" for kind in ("metro", "fare", "access", "places")},
        }},
        "rent_units": [{
            "city": CITY, "layout": "2br", "rental_type": "entire", "price_type": "listing",
            "rent_version": version, "observed_from": observed_to, "observed_to": observed_to,
            "published_at": "2026-12-09T00:00:00Z", "approved_source_ids": ["approved-local"],
            "quality": {"accepted": True, "qualified_communities": 1, "covered_stations": 1,
                        "eligible_stations": 2, "coordinate_match_rate": .98},
        }],
    }
    path = directory / "release_manifest.json"
    write_artifact(path, manifest)
    write_artifact(root / "active_manifest.json", {
        "release_id": release_id, "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    })
    return candidate, missing


@pytest.fixture
def release_api(tmp_path):
    rows = publish(tmp_path, "first", 3000)
    config = city_config()
    app = create_app(
        data_dir=tmp_path / "data" / "processed", registry=CityConfigRegistry({CITY: config}), clock=lambda _: TODAY,
    )
    with TestClient(app) as client:
        yield client, tmp_path, rows


def test_health_and_cities_use_opened_unit_and_metro_without_valhalla(release_api):
    client, _, _ = release_api
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["ready"]
    payload = client.get("/api/v1/cities").json()
    first, = payload["cities"]
    assert payload["release_id"] == "first"
    assert first["modes"] == ["metro"] and first["open_layouts"] == ["2br"]
    assert first["service_area"]["status"] == "verified"
    assert first["rent_units"][0]["coverage"]["covered_stations"] == 1


def test_place_alias_lookup_same_name_ids_and_privacy(release_api):
    client, _, _ = release_api
    endpoint = "/api/v1/places/search"
    response = client.get(endpoint, params={"city": CITY, "q": "Ｃｅｎｔｒａｌ"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert [row["place_id"] for row in response.json()["items"]] == ["public-a", "public-b"]
    assert "gcj02_lat" in response.json()["items"][0]["point"]
    assert client.get(endpoint, params={"city": CITY, "q": "unmatched"}).json()["items"] == []


def test_heatmap_bbox_uses_wgs84_and_missing_rents_are_null(release_api):
    client, _, (candidate, missing) = release_api
    endpoint = f"/api/v1/cities/{CITY}/heatmap"
    data = client.get(endpoint).json()
    unknown, = [row for row in data["coarse_heatmap"] if row["h3_cell"] == missing.h3_cell]
    assert unknown["coverage"] == "missing" and unknown["rent_median"] is None
    assert data["station_heatmap"][0]["rent_median"] is None
    edges = {"west_lng": 119.99, "east_lng": 120.01, "south_lat": 29.99, "north_lat": 30.01}
    response = client.get(endpoint, params=edges)
    assert response.status_code == 200, response.text
    inside, = response.json()["coarse_heatmap"]
    assert inside["h3_cell"] == candidate.h3_cell
    ring = inside["geometry"]["coordinates"][0]
    assert ring[0] == ring[-1] and abs(ring[0][0] - 120) < .01
    assert client.get(endpoint, params={"west_lng": 120}).status_code == 422


def test_detail_and_data_status_pin_explicit_versions_and_freshness(release_api):
    client, root, _ = release_api
    endpoint = "/api/v1/communities/community"
    query = {"city": CITY, "layout": "2br"}
    detail = client.get(endpoint, params=query).json()
    assert (detail["release_id"], detail["rent_version"], detail["area_p25"], detail["area_p75"]) == (
        "first", "rent-first", 50, 70,
    )
    assert detail["approved_source_ids"] == ["approved-local"]
    publish(root, "second", 3400, observed_to="2026-08-09")
    latest = client.get(endpoint, params=query).json()
    assert (latest["release_id"], latest["rent_median"], latest["freshness"]) == ("second", 3400, "stale")
    pinned = client.get(endpoint, params={**query, "release_id": "first"}).json()
    assert pinned["rent_median"] == 3000 and pinned["release_id"] == "first"
    assert client.get(endpoint, params={**query, "release_id": "missing"}).status_code == 404
    assert client.get(endpoint, params={**query, "price_type": "transaction"}).status_code == 404
    status = client.get("/api/v1/data/status", params=query).json()
    assert status["algorithm_version"] == "wp3"
    assert status["traffic"][CITY]["fare_version"] == "f3"
    unit, = status["rent_units"]
    assert (unit["age_days"], unit["rent_version"], unit["freshness"]) == (122, "rent-second", "stale")
    assert unit["quality"]["coordinate_match_rate"] == .98
    assert client.get("/api/v1/data/status", params={"release_id": "../first"}).status_code == 404


def test_route_rehydrates_optimize_result_and_reports_mismatch(release_api):
    client, root, _ = release_api
    work = workplace(at=point(6))
    optimized = client.post("/api/v1/optimize", json=request_body(work)).json()
    assert optimized["metadata"]["route_strategy"] == "fastest_valid"
    commute, = optimized["schemes"]["best_value"]["commute_by_workplace"]
    request = {"city": CITY, "workplace": work, "community_id": "community", "route_id": commute["route_id"]}
    endpoint = "/api/v1/routes/metro"
    response = client.post(endpoint, json=request)
    assert response.status_code == 200, response.text
    route = response.json()
    assert route["release_id"] == "first" and route["versions"]["fare_version"] == "f3"
    assert route["fare_status"] == "verified" and route["one_way_fare"] == commute["one_way_fare"] == 4.5
    assert [segment["kind"] for segment in route["segments"]] == ["home_walk", "initial_wait", "ride", "work_walk"]
    assert route["segments"][2]["direction_id"] == "outbound"
    assert route["one_way_minutes"] == pytest.approx(sum(segment["minutes"] for segment in route["segments"]))
    publish(root, "second", 4000)
    assert client.post(endpoint, json={**request, "release_id": "first"}).json()["release_id"] == "first"
    assert client.post(endpoint, json={**request, "route_id": "conflict"}).status_code == 409
    assert client.post(endpoint, json={**request, "release_id": "expired"}).status_code == 404
    assert client.post(endpoint, json={**request, "community_id": "bad"}).status_code == 404


def test_modified_transport_artifact_prevents_opening_release(release_api):
    _, root, _ = release_api
    path = root / "releases" / "first" / "fare.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ReleaseUnavailable):
        LocalReleaseSource(root).pin("first")
