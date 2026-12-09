import hashlib
import json
import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.release_reader import LocalReleaseSource
from backend.app.main import create_app
from backend.tests.wp2_fixtures import CITY, TODAY, city_config, home, point, request_body, workplace


def test_default_reader_pins_real_release_and_never_reads_legacy_database(tmp_path):
    release = tmp_path / "releases" / "fixture"
    release.mkdir(parents=True)
    processed = tmp_path / "data" / "processed"
    processed.mkdir(parents=True)
    (processed / "rent_map.db").write_text("legacy never valid for production", encoding="utf-8")
    text = (Path(__file__).parents[2] / "docs" / "TECH_SPEC.md").read_text(encoding="utf-8")
    _, ddl = re.findall(r"```sql\n(.*?)\n```", text, flags=re.S)
    candidate = home("start", 3000, point())
    db_path = release / "rent_map.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO communities VALUES(?,?,?,?,?,?,?,?,?,?)", (
            CITY, candidate.id, candidate.name, candidate.district, None, candidate.point.lat,
            candidate.point.lng, candidate.h3_cell, "unused-res9", "catalog1",
        ))
        db.execute("INSERT INTO community_rent_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            CITY, candidate.id, "2br", "entire", "listing", "rent1", "2026-12-01", "2026-12-08",
            2800, 3000, 3200, 6, None, None, "qualified", '["approved-fixture"]',
        ))
        db.execute("INSERT INTO coarse_grid_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            CITY, "2br", "entire", "listing", "rent1", candidate.h3_cell, 2800, 3000, 3200, 6, 1, "qualified",
        ))

    destination = point(8)
    metro_file = release / "metro_fixture.json"
    metro_file.write_text(json.dumps({
        "city": CITY, "coord_type": "wgs84", "stats": {},
        "stations": [{"name": name, "latitude": loc.lat, "longitude": loc.lng}
                     for name, loc in (("Start", point()), ("End", destination))],
        "minutes": [[0, 17], [17, 0]],
    }), encoding="utf-8")
    artifacts = {
        path.name: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size_bytes": path.stat().st_size}
        for path in (db_path, metro_file)
    }
    manifest = {
        "schema_version": 1, "release_id": "fixture", "algorithm_version": "wp2",
        "artifacts": artifacts, "traffic": {CITY: {
            "metro_path": metro_file.name, "metro_version": "m1", "fare_version": "f1", "access_version": "a1",
        }},
        "rent_units": [{
            "city": CITY, "layout": "2br", "rental_type": "entire", "price_type": "listing",
            "rent_version": "rent1", "observed_from": "2026-12-01", "observed_to": "2026-12-08",
            "published_at": "2026-12-09T00:00:00Z", "approved_source_ids": ["approved-fixture"],
            "quality": {"accepted": True, "qualified_communities": 1, "eligible_stations": 2, "covered_stations": 2},
        }],
    }
    raw_manifest = json.dumps(manifest).encode()
    (release / "release_manifest.json").write_bytes(raw_manifest)
    pointer = tmp_path / "active_manifest.json"
    pointer.write_text(json.dumps({
        "release_id": "fixture", "manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
    }), encoding="utf-8")

    source = LocalReleaseSource(tmp_path)
    pinned = source.pin()
    assert pinned.release_id == "fixture"
    assert source.pin() is pinned
    app = create_app(data_dir=processed, registry=CityConfigRegistry({CITY: city_config()}), clock=lambda _: TODAY)
    with TestClient(app) as client:
        assert client.get("/health").json()["ready"]
        result = client.post("/api/v1/optimize", json=request_body(workplace(at=destination)))
        assert result.status_code == 200
        body = result.json()
        assert (body["metadata"]["release_id"], body["metadata"]["rent_version"]) == ("fixture", "rent1")
        assert body["schemes"]["shortest_commute"]["total_commute_minutes"] == 20
        assert body["schemes"]["best_value"] is None
        assert body["feasible_h3_cells"] == [candidate.h3_cell]
        heatmap = client.get(f"/api/v1/cities/{CITY}/heatmap")
        assert heatmap.json()["coarse_heatmap"][0]["h3_cell"] == candidate.h3_cell
        assert len(heatmap.json()["coarse_heatmap"][0]["gcj02_boundary"]) == 6
        pointer.unlink()
        assert client.get("/health").status_code == 503
    assert pinned.candidates(pinned.units[0])[0].id == "start"
