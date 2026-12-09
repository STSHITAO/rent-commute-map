"""Seed explicit benchmark rents around every real Shanghai and Nanjing metro station."""

import argparse
import json
import re
from pathlib import Path

import numpy as np

from backend.app.db.raw_store import DEFAULT_RAW_DB
from backend.app.db.rent_store import RentStore
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.services.geo import Point, distance_km, distances_km
from backend.scripts.etl_rent_data import METRO_DIR, MONTH_PATTERN, ingest_records

# Station anchors name illustrative local market zones. Amounts are benchmark assumptions.
ZONES = {
    "shanghai": (
        ("浦东新区", "陆家嘴", 1.22), ("静安区", "静安寺", 1.18),
        ("黄浦区", "人民广场", 1.13), ("徐汇区", "徐家汇", 1.12),
        ("长宁区", "中山公园", 1.08), ("普陀区", "长寿路", 1.01),
        ("虹口区", "四川北路", 1.02), ("杨浦区", "五角场", 0.99),
        ("浦东新区", "张江高科", 1.04), ("浦东新区", "滴水湖", 0.78),
        ("浦东新区", "川沙", 0.83), ("闵行区", "莘庄", 0.86),
        ("松江区", "松江大学城", 0.76), ("嘉定区", "嘉定北", 0.74),
        ("宝山区", "宝杨路", 0.78), ("青浦区", "青浦新城", 0.76),
        ("奉贤区", "奉贤新城", 0.74), ("昆山市", "花桥", 0.61),
    ),
    "nanjing": (
        ("秦淮区", "新街口", 1.17), ("鼓楼区", "鼓楼", 1.09),
        ("建邺区", "元通", 1.20), ("建邺区", "奥体东", 1.13),
        ("玄武区", "明故宫", 1.04), ("雨花台区", "软件大道", 0.94),
        ("雨花台区", "南京南站", 0.96), ("江宁区", "百家湖", 0.86),
        ("江宁区", "中国药科大学", 0.74), ("栖霞区", "仙林中心", 0.86),
        ("栖霞区", "栖霞山", 0.77), ("浦口区", "浦口万汇城", 0.83),
        ("浦口区", "泰山新村", 0.84), ("六合区", "雄州", 0.69),
        ("溧水区", "溧水", 0.68), ("高淳区", "高淳", 0.64),
        ("句容市", "句容", 0.64),
    ),
}
MARKETS = {
    "shanghai": (3300, 6600, 9.0, "人民广场", 202612),
    "nanjing": (1750, 3650, 7.0, "新街口", 202613),
}
ROOM_FACTOR = {"1br": 0.72, "2br": 1.0, "3br": 1.36}
SAMPLES = (0.90, 0.96, 1.00, 1.02, 1.06, 1.12)


def generate_benchmarks(network: MetroNetwork, month: str, *, communities_per_station: int = 3):
    city = network.city
    floor, premium, range_km, core_name, seed = MARKETS[city]
    rng = np.random.default_rng(seed)
    anchors = [
        (district, name, multiplier, network.points[network.names.index(name)])
        for district, name, multiplier in ZONES[city]
        if name in network.names
    ]
    if not anchors:
        raise ValueError(f"No benchmark zone anchors matched {city} metro stations.")
    anchor_points = [anchor[3] for anchor in anchors]
    core = network.points[network.names.index(core_name)] if core_name in network.names else anchor_points[0]
    for index, (name, station) in enumerate(zip(network.names, network.points, strict=True)):
        station_distances = distances_km(station, network.points)
        other = station_distances[station_distances > 0]
        close_offset = min(0.08, float(other.min()) * 0.28) if other.size else 0.08
        for community_index in range(communities_per_station):
            angle = rng.uniform(0, 2 * np.pi)
            offset = close_offset if community_index == 0 else rng.uniform(0.15, 0.75)
            lat = station.lat + offset * np.sin(angle) / 110.95
            lng = station.lng + offset * np.cos(angle) / (110.95 * np.cos(np.radians(lat)))
            point = Point(lat=lat, lng=lng)
            district, subdistrict, factor, _ = anchors[int(distances_km(point, anchor_points).argmin())]
            center_distance = float(distance_km(core, point))
            reference_rent = (floor + premium * np.exp(-((center_distance / range_km) ** 1.2))) * factor
            reference_rent *= rng.uniform(0.87, 1.14)
            common = {
                "city": city,
                "community_name": f"{name}站基准小区{index + 1:03d}-{community_index + 1}",
                "district": district, "subdistrict": subdistrict,
                "lng": float(lng), "lat": float(lat), "coord_type": "wgs84",
                "source": "benchmark_seed", "data_tier": "benchmark_seed", "snapshot_month": month,
            }
            for room, room_factor in ROOM_FACTOR.items():
                for sample in SAMPLES:
                    yield {
                        **common, "room_type": room,
                        "monthly_rent": round(float(reference_rent * room_factor * sample) / 10) * 10,
                    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True, help="Snapshot month in YYYY-MM format")
    parser.add_argument("--db", type=Path, default=DEFAULT_RAW_DB.with_name("benchmark_rent_map.db"))
    parser.add_argument("--metro-dir", type=Path, default=METRO_DIR)
    args = parser.parse_args()
    if not re.fullmatch(MONTH_PATTERN, args.month):
        parser.error("--month must use YYYY-MM")
    store = RentStore(args.db)
    networks = [MetroNetwork.load(args.metro_dir / f"metro_{city}.json") for city in ZONES]
    stats = ingest_records(
        (row for network in networks for row in generate_benchmarks(network, args.month)),
        store, args.metro_dir,
    )
    print(json.dumps(stats, ensure_ascii=False))
    for city in ZONES:
        print(city, json.dumps(store.counts(city), ensure_ascii=False))


if __name__ == "__main__":
    main()
