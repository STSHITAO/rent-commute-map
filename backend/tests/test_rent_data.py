import json
import sqlite3
from datetime import datetime
from pathlib import Path

import h3
import httpx
import pytest

from backend.app.db.rent_store import RentStore, SnapshotData
from backend.app.services.geo import Point, bd09_to_wgs84, distance_km, wgs84_to_bd09
from backend.scripts.collect_rent_listings import (
    CollectionPaused, LianjiaCollector, import_csv, load_catalog, parse_lianjia_html,
)
from backend.scripts.etl_rent_data import ingest_records, read_records


@pytest.fixture
def metro_data(tmp_path):
    points = [(121.48, 31.23), (121.495, 31.23), (121.52, 31.23), (121.54, 31.23)]
    data = {
        "city": "shanghai", "coord_type": "wgs84", "stats": {"station_count": 4},
        "stations": [
            {"name": f"站{index}", "longitude": point[0], "latitude": point[1]}
            for index, point in enumerate(points)
        ],
        "minutes": [[abs(i - j) * 6 for j in range(4)] for i in range(4)],
    }
    (tmp_path / "metro_shanghai.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def observation(name, rent, *, point=(121.48, 31.23), source="open_dataset", month="2026-12"):
    return {
        "city": "shanghai", "community_name": name, "district": "浦东新区", "subdistrict": "陆家嘴",
        "lng": point[0], "lat": point[1], "coord_type": "wgs84", "room_type": "2br",
        "monthly_rent": rent, "source": source, "snapshot_month": month,
    }


def test_bd09_to_wgs84_round_trip_under_ten_meters():
    point = Point(lat=31.2304, lng=121.4737)
    bd = wgs84_to_bd09(point)
    assert abs(bd.lng - point.lng) > 0.001
    assert distance_km(point, bd09_to_wgs84(bd)) < 0.01


def test_rent_etl_filters_outliers_projects_coordinates_and_rolls_up(metro_data):
    store = RentStore(metro_data / "rent_map.db")
    cell = h3.latlng_to_cell(31.23, 121.48, 8)
    neighbor = sorted(set(h3.grid_disk(cell, 1)) - {cell})[0]
    neighbor_lat, neighbor_lng = h3.cell_to_latlng(neighbor)
    raw = wgs84_to_bd09(Point(lat=31.23, lng=121.48))
    rows = [
        {**observation("甲", price), "lng": raw.lng, "lat": raw.lat, "coord_type": "bd09"}
        for price in (1000, 1020, 1040, 1060, 5000, 499, 50001)
    ]
    rows.append(observation("乙", 2000, point=(neighbor_lng, neighbor_lat)))
    stats = ingest_records(rows, store, metro_data)
    assert stats == {"sample_count": 5, "rejected": 3, "snapshots": 2}
    with store.snapshot("shanghai", "2br") as selected:
        fine = {row["name"]: row for row in selected.communities()}
        grids = {row["h3_cell"]: row for row in selected.grids()}
        stations = selected.stations()
    assert fine["甲"]["rent_median"] == 1030
    assert (fine["甲"]["rent_p25"], fine["甲"]["rent_p75"]) == (1015, 1045)
    assert fine["甲"]["h3_res9"] == h3.latlng_to_cell(31.23, 121.48, 9)
    assert distance_km(Point(lat=fine["甲"]["lat"], lng=fine["甲"]["lng"]), Point(lat=31.23, lng=121.48)) < 0.01
    assert fine["甲"]["nearest_station_name"] == "站0"
    assert grids[cell]["sample_count"] == 4
    assert grids[neighbor]["sample_count"] == 1
    assert grids[neighbor]["rent_median"] < fine["乙"]["rent_median"]
    assert grids[neighbor]["is_smoothed"] == 1
    assert grids[neighbor]["data_tier"] == "open_dataset"
    assert sum(row["sample_count"] for row in stations) == 5


def test_rent_store_cohorts_are_idempotent_and_prefer_observed_data(metro_data):
    store = RentStore(metro_data / "rent_map.db")
    initial = [observation("公开数据", 4000), observation("模拟数据", 2000, source="benchmark_seed", month="2027-01")]
    ingest_records(initial, store, metro_data)
    ingest_records(initial, store, metro_data)
    assert store.counts("shanghai")["snapshots"] == 2
    with store.snapshot("shanghai", "2br") as selected:
        assert selected.month == "2026-12"
        assert selected.data_tier == "open_dataset"
        assert selected.communities()[0]["rent_median"] == 4000
        assert selected.communities([]) == []
    with pytest.raises(sqlite3.IntegrityError):
        store.replace_snapshots(
            [("shanghai", "2026-12", "open_dataset")],
            SnapshotData([], [{
                "community_id": "missing", "snapshot_month": "2026-12", "room_type": "2br",
                "rent_median": 6000, "rent_p25": 5000, "rent_p75": 7000, "sample_count": 3,
                "data_tier": "open_dataset", "updated_at": "2026-12-08T00:00:00+00:00",
            }], [], []),
        )
    with store.snapshot("shanghai", "2br") as selected:
        assert selected.communities()[0]["rent_median"] == 4000
    ingest_records([observation("公开数据", 4100)], store, metro_data)
    with store.snapshot("shanghai", "2br") as selected:
        assert selected.communities()[0]["rent_median"] == 4100
    with store.snapshot("nanjing", "2br") as selected:
        assert selected is None


def test_csv_mapping_into_six_field_jsonl_and_etl(metro_data):
    path = metro_data / "input.csv"
    path.write_text("名称,价格,纬度,经度\n样例,6700,31.23,121.48\n", encoding="utf-8")
    output = metro_data / "output.jsonl"
    mapping = {"community_name": "名称", "monthly_rent": "价格", "lat": "纬度", "lng": "经度"}
    defaults = {
        "city": "shanghai", "district": "浦东新区", "subdistrict": "陆家嘴",
        "coord_type": "wgs84", "room_type": "两居", "snapshot_month": "2026-12",
    }
    assert import_csv(path, output, mapping, defaults, {}) == 1
    record, = list(read_records([output]))
    assert len(record) == 6
    store = RentStore(metro_data / "rent_map.db")
    assert ingest_records([record], store, metro_data)["sample_count"] == 1


def test_lianjia_html_and_captcha_resume_using_local_fixtures(tmp_path):
    fixture = Path(__file__).with_name("fixtures") / "lianjia_listings.html"
    html = fixture.read_text(encoding="utf-8")
    listings, end = parse_lianjia_html(html)
    assert not end
    assert [(row.community_name, row.room_type, row.monthly_rent) for row in listings] == [
        ("样例小区", "2br", 6500),
    ]
    with pytest.raises(CollectionPaused):
        parse_lianjia_html("<title>安全验证</title><input id='captcha'>")

    catalog_path = tmp_path / "catalog.csv"
    catalog_path.write_text(
        "city,community_name,district,subdistrict,lng,lat,coord_type\n"
        "shanghai,样例小区,浦东新区,陆家嘴,121.48,31.23,wgs84\n", encoding="utf-8",
    )
    output = tmp_path / "collected.jsonl"
    requests = []

    def transport(request):
        requests.append(request.url.path)
        if len(requests) == 1:
            return httpx.Response(200, text=html)
        if len(requests) == 2:
            return httpx.Response(200, text="<title>请输入验证码</title>")
        return httpx.Response(200, text="<div class='content__empty'></div>")

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        collector = LianjiaCollector(
            "shanghai", "pudong", "2026-12", load_catalog(catalog_path), client, delay=(0, 0),
            clock=lambda: datetime.fromisoformat("2026-12-03T04:00:00+00:00"),
        )
        state = collector.run(output, 5)
        assert state["next_page"] == 2 and "paused" in state
        assert collector.run(output, 5) == state
        completed = collector.run(output, 5, resume=True)
        assert completed["completed"]
    assert requests == ["/zufang/pudong/pg1/", "/zufang/pudong/pg2/", "/zufang/pudong/pg2/"]
    result, = list(read_records([output]))
    assert result["monthly_rent"] == 6500
    assert result["source_listing_id"] == "fixture-01"
    assert result["observed_at"] == "2026-12-03T04:00:00.000000Z"
    assert (result["rental_type"], result["price_type"], result["area_sqm"], result["listing_status"]) == (
        None, "listing", 60, "active",
    )
    assert "本地测试房源文本" not in output.read_text(encoding="utf-8")
    assert "fixture.jpg" not in output.read_text(encoding="utf-8")
