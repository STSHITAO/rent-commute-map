import json

import h3
import httpx
from fastapi.testclient import TestClient

from backend.app.db.rent_store import RentStore
from backend.app.main import create_app
from backend.app.services.geo import distance_km
from backend.scripts.etl_rent_data import ingest_records


def test_db_optimization_and_heatmap_with_explicit_candidate_compatibility(tmp_path):
    points = [(121.48, 31.23), (121.50, 31.23), (121.54, 31.23)]
    matrix = {
        "city": "shanghai", "coord_type": "wgs84", "stats": {"station_count": 3},
        "stations": [
            {"name": f"站{index}", "longitude": point[0], "latitude": point[1]}
            for index, point in enumerate(points)
        ],
        "minutes": [[abs(i - j) * 8 for j in range(3)] for i in range(3)],
    }
    (tmp_path / "metro_shanghai.json").write_text(json.dumps(matrix), encoding="utf-8")
    records = [
        {
            "city": "shanghai", "community_name": f"小区{index}", "district": "浦东",
            "subdistrict": "", "lng": lng, "lat": lat, "coord_type": "wgs84", "room_type": "2br",
            "monthly_rent": rent, "source": "benchmark_seed", "snapshot_month": "2026-12",
        }
        for index, ((lng, lat), rent) in enumerate(zip(points, [7000, 8000, 4000], strict=True))
    ]
    ingest_records(records, RentStore(tmp_path / "rent_map.db"), tmp_path, smooth=False)
    body = {
        "city": "shanghai", "layout": "两居", "max_total_commute_minutes": 120,
        "max_monthly_rent": 5500,
        "workplaces": [
            {"name": name, "longitude": lng, "latitude": lat, "mode": "metro",
             "max_commute_minutes": 80, "time_value_yuan_per_hour": 30}
            for name, (lng, lat) in zip(("A", "B"), points[:2], strict=True)
        ],
    }

    def no_network(request):
        raise AssertionError("This scenario must stay on the local metro graph.")

    with TestClient(create_app(tmp_path, transport=httpx.MockTransport(no_network))) as client:
        response = client.post("/api/v1/optimize", json=body)
        empty = client.post("/api/v1/optimize", json={**body, "candidates": []})
        heat = client.get("/api/v1/cities/shanghai/heatmap?room_type=2br")
        missing = client.get("/api/v1/cities/nanjing/heatmap?room_type=2br")
        assert client.get("/api/v1/cities/shanghai/heatmap?room_type=4br").status_code == 422
    assert response.status_code == heat.status_code == empty.status_code == missing.status_code == 200
    result = response.json()
    assert result["baseline_monthly_rent"] == 7500
    assert result["best_value"]["community"]["name"] == "小区2"
    assert result["best_value"]["monthly_rent_savings"] == 3500
    assert result["data_tier"] == "benchmark_seed"
    assert len(result["coarse_heatmap"]) == 3
    assert sum(row["feasible"] for row in result["coarse_heatmap"]) == 1
    best = result["pareto_frontier"][0]["community"]
    assert (best["rent_p25"], best["rent_p75"], best["sample_count"]) == (4000, 4000, 1)
    assert best["nearest_station_name"] == "站2"
    assert best["data_tier"] == "benchmark_seed"
    assert best["gcj02_lng"] != best["longitude"]
    for row in heat.json()["coarse_heatmap"]:
        lat, lng = h3.cell_to_boundary(row["h3_cell"])[0]
        shifted_lat, shifted_lng = row["gcj02_boundary"][0]
        assert distance_km((lng, lat), (shifted_lng, shifted_lat)) > 0.01
        assert "total_commute_minutes" not in row
    assert len(heat.json()["station_heatmap"]) == 3
    assert missing.json()["coarse_heatmap"] == []
    assert empty.json()["best_value"] is None
    assert "coarse_heatmap" not in empty.json()


def test_coarse_fallback_reroutes_the_closest_to_feasible_cell():
    from backend.app.engine.interfaces import RoutingProvider
    from backend.app.engine.rent_optimizer import optimize_rents
    from backend.app.schemas.optimize import OptimizeRequest

    class Routes(RoutingProvider):
        def get_commute_minutes(self, origin, mode, target_ids):
            return {"0": {121.1: 33, 121.2: 31, 121.201: 25}[origin[0]]}

    class Snapshot:
        def grids(self):
            return [
                {"h3_cell": "A", "center_lng": 121.1, "center_lat": 31.23, "rent_median": 2000},
                {"h3_cell": "B", "center_lng": 121.2, "center_lat": 31.23, "rent_median": 3000},
            ]

        def communities(self, cells=None):
            if cells is not None:
                assert cells == ["B"]
            return [{
                "community_id": "home", "name": "near center", "lng": 121.201, "lat": 31.23,
                "rent_median": 3100,
            }]

    request = OptimizeRequest(
        layout="2br", max_monthly_rent=4000, max_total_commute_minutes=30,
        workplaces=[{
            "longitude": 121.225, "latitude": 31.23, "name": "A", "mode": "metro",
            "max_commute_minutes": 30, "time_value_yuan_per_hour": 30,
        }],
    )
    result = optimize_rents(request, Snapshot(), Routes(), top_grid_count=1)
    assert all(not grid["feasible"] for grid in result.coarse_heatmap)
    assert result.result.best_value.community.id == "home"
    assert result.frontier[0].total_commute_minutes == 25
