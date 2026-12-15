"""Read-only research aggregates, workplaces and versioned transport inputs for the two-city demo."""

import csv
import json
import re
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import h3
import numpy as np

from .config.city_config import CityConfigRegistry
from .demo_graph import DemoGraph, DemoProvider
from .demo_walk import DemoWalks
from .engine.optimizer import CandidateCommunity
from .read_api import _normalized, _place_rank
from .schemas.optimize import Coverage
from .services.geo import Point, wgs84_to_gcj02

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data/local/wp4b/demo"
ALGORITHM = "demo-wide-3"
PRODUCTS = {
    "entire_1br": ("1br", "entire", "listing"),
    "entire_2br": ("2br", "entire", "listing"),
    "shared": ("1br", "shared", "listing"),
    "per_room": ("1br", "shared", "listing"),
}


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _version(*paths):
    digest = sha256()
    for path in paths:
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


def load_rents(path, cfg, *, area=False, averages=False):
    groups, info, points = defaultdict(dict), {}, {}
    zone = ZoneInfo(cfg.timezone)

    def local_day(value):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Unzoned observation")
        return stamp.astimezone(zone).date()

    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            unit = PRODUCTS.get(row["segment"])
            if m := re.fullmatch(r"entire_([1-9]\d*br)", row["segment"]):
                unit = (m[1], "entire", "listing")
            if averages:
                mode = row["rental_type"]
                if (
                    mode not in ("entire", "shared")
                    or row["segment"] != "community_" + mode
                    or row["method"] != "community_mean"
                ):
                    raise ValueError("Unexpected average price basis")
                unit = ("any", mode, "listing")
            if not unit or (not averages and "model_rent" not in row and int(row["n"]) < 3):
                continue
            p = Point(lat=float(row["lat"]), lng=float(row["lng"]))
            cid = row["community_id"]
            n = int(row["n"])
            method = row.get("method", "observed")
            if (
                n < 0
                or area != (n == 0)
                or area != (method == "area_reference")
                or (area and row["median"])
                or (not area and not row["median"])
            ):
                raise ValueError(f"Inconsistent count or price basis {cid}")
            price = float(row["mean_rent"] if averages else row.get("model_rent") or row["median"])
            raw = None if area else float(row["median"])
            q1 = float(row["local_p25" if area else "p25"])
            q3 = float(row["local_p75" if area else "p75"])
            c = CandidateCommunity(
                id=cid,
                name=row["name"],
                district=row["district"],
                point=p,
                rent=price,
                rent_p25=q1,
                rent_p75=q3,
                h3_cell=h3.latlng_to_cell(p.lat, p.lng, 8),
                independent_sample_count=n,
                observed_from=local_day(row["start"]),
                observed_to=local_day(row["end"]),
                confidence="reference" if n >= 6 else "low_sample",
            )
            if (
                row["city"] != cfg.city_id
                or row["rental_type"] != unit[1]
                or not cfg.contains_point(p)
                or not 0 < q1 <= (price if area else raw) <= q3
                or not np.isfinite(q3)
                or not np.isfinite(price)
                or price <= 0
                or (method != "shrunk" and not area and not averages and raw != price)
                or (averages and n == 1 and raw != price)
                or (method == "shrunk" and n not in (1, 2))
                or c.observed_from > c.observed_to
                or cid in groups[unit]
                or points.setdefault(cid, p) != p
                or not row["coordinate_source"]
            ):
                raise ValueError(f"Invalid or conflicting aggregate {cid}")
            groups[unit][cid] = c
            detail = dict(
                segment=row["segment"],
                source_count=int(row["source_count"]),
                source_families=int(row["families"]),
                coordinate_source=row["coordinate_source"],
                observed_rent_median=raw,
                method=method,
            )
            for field in ("area_p25", "area_median", "area_p75"):
                detail[field] = float(row[field]) if row.get(field) else None
            for field in ("neighbors", "support_n", "max_distance_m"):
                detail[field] = int(row[field]) if row.get(field) else 0
            if averages:
                detail["rent_mean"] = price
            info[unit, cid] = detail
    if not groups and not area:
        raise ValueError(f"No real aggregates for {cfg.city_id}")
    return dict(groups), info, points


def workplace_index(cfg, graph, anchors, sites, aliases):
    places = {}
    for station in graph.stations:
        lines = sorted({s.line_id for s in graph.by_station[station.station_id]})
        places[station.station_id] = dict(
            place_id=station.station_id,
            name=station.name,
            district=None,
            type="metro_station",
            aliases=[
                station.name + "地铁站",
                station.name + "站",
                *[f"{line}号线{station.name}" for line in lines],
                *aliases.get(station.name, []),
            ],
            point=station.point,
        )
    for row in [*anchors, *sites]:
        pid = "osm:" + row["osm"]
        point = Point(lat=row["lat"], lng=row["lng"])
        if row["kind"] == "station" or pid in places or not cfg.contains_point(point):
            continue
        name = row["name"]
        places[pid] = dict(
            place_id=pid,
            name=name,
            district=None,
            type=row["kind"],
            aliases=aliases.get(name, []),
            point=point,
        )
    return list(places.values())


def residential_directory(city):
    """One location per community ID, including locations with no quote."""
    homes = {}
    for pool in (city.area_groups, city.groups, city.mean_groups):
        for group in pool.values():
            homes.update(group)
    return homes


def residential_places(city):
    return [
        dict(
            place_id="home:" + h.id,
            name=h.name,
            district=h.district,
            type="residential",
            aliases=[h.district + h.name],
            point=h.point,
        )
        for h in residential_directory(city).values()
    ]


class DemoCity:
    def __init__(self, cfg, config, anchors):
        self.cfg = cfg
        city = cfg.city_id
        options = config["cities"][city]
        csv_path = ROOT / config["rents_dir"] / city / "combined-rents.csv"
        files = [
            DATA / f"{city}-{suffix}"
            for suffix in ("lines.json", "meters.json", "walk.npz", "poi.json", "entrances.json")
        ]
        other_path = csv_path.with_name("area-rents.csv")
        mean_path = DATA / f"{city}-means.csv"
        versions = [csv_path, other_path]
        self.mean_groups = {}
        self.mean_stats = None
        self.groups, self.info, self.points = load_rents(csv_path, cfg)
        self.area_groups, other, points = load_rents(other_path, cfg, area=True)
        if self.points.keys() & points.keys():
            raise ValueError("An observed community cannot be a no-sample reference")
        self.observed_count = len(self.points)
        self.info.update(other)
        self.points.update(points)
        self.area_count = len(points)
        if mean_path.is_file():
            versions.append(mean_path)
            self.mean_groups, details, locations = load_rents(mean_path, cfg, averages=True)
            self.info.update(details)
            for cid, point in locations.items():
                if self.points.setdefault(cid, point) != point:
                    raise ValueError("Conflicting community coordinates")
            mean_rows = [r for group in self.mean_groups.values() for r in group.values()]
            self.mean_stats = dict(
                communities=len(locations),
                samples=sum(r.independent_sample_count for r in mean_rows),
                observed_to=max(r.observed_to for r in mean_rows),
            )
            # A newly observed location must no longer be advertised as having no samples.
            for bucket in self.area_groups.values():
                for cid in locations.keys() & bucket.keys():
                    del bucket[cid]
            self.area_count = len(points.keys() - locations.keys())
        self.rent_version = "sample-" + _version(*versions)
        version = _version(
            *files,
            ROOT / "config/city_demo.json",
            ROOT / f"config/cities/{city}.yaml",
            ROOT / "config/collection/catchment_centers.json",
        )
        self.traffic = dict(
            metro_version="osm-" + version,
            fare_version=cfg.fare.policy_id + "-estimated-" + version,
            access_version="foot-" + version,
            places_version="poi-homes-" + version + "-" + self.rent_version,
        )
        self.graph = DemoGraph(cfg, _json(files[0]), _json(files[1]), options, config["transfer_walk_min"])
        walks = DemoWalks(
            cfg, self.graph, files[2], config["max_snap_m"], self.points.values(), _json(files[4])
        )
        walks.prime()
        self.routing = DemoProvider(self.graph, walks, self.traffic["metro_version"])
        self.places = workplace_index(cfg, self.graph, anchors, _json(files[3]), options["aliases"])
        self.places.extend(residential_places(self))
        self.station_names = {s.station_id: s.name for s in self.graph.stations}
        self.units = []
        for unit in sorted(self.groups):
            rows = list(self.groups[unit].values())
            self.units.append(
                dict(
                    city=city,
                    layout=unit[0],
                    rental_type=unit[1],
                    price_type=unit[2],
                    rent_version=self.rent_version,
                    observed_from=min(c.observed_from for c in rows),
                    observed_to=max(c.observed_to for c in rows),
                    accepted=False,
                    published_at=None,
                    coverage=self.coverage(rows),
                    coverage_metro_version=self.traffic["metro_version"],
                    quality=dict(
                        independent_sample_count=sum(c.independent_sample_count for c in rows),
                        six_or_more=sum(c.independent_sample_count >= 6 for c in rows),
                    ),
                    min_samples=1,
                    approved_source_ids=[],
                )
            )

    def coverage(self, rows):
        threshold = self.cfg.access.coverage_walk_minutes
        served = np.zeros(len(self.graph.stations), dtype=bool)
        for c in rows:
            served |= self.routing.access.walks(c.point, threshold) <= threshold
        return Coverage(
            qualified_communities=len(rows), covered_stations=int(served.sum()), eligible_stations=len(served)
        )

    def search(self, q, limit):
        query = _normalized(q)
        if not query:
            return []
        matches = []
        for priority, item in enumerate(self.places):
            rank = _place_rank(item, query)
            if rank is not None:
                campus = item["type"] in {"university", "college"}
                matches.append((rank, len(item["name"]), not campus, priority, item))
        return [dict(item, point=wgs84_to_gcj02(item["point"])) for *_, item in sorted(matches)[:limit]]


class DemoCatalog:
    def __init__(self):
        config = _json(ROOT / "config/city_demo.json")
        centers = _json(ROOT / "config/collection/catchment_centers.json")
        if centers["crs"] != "wgs84":
            raise ValueError("Expected WGS84 centers")
        configs = CityConfigRegistry.load()
        self.cities = {
            key: DemoCity(configs[key], config, centers["cities"].get(key, [])) for key in config["cities"]
        }
        inputs = [(k, c.rent_version, c.traffic) for k, c in self.cities.items()]
        self.release_id = (
            "demo-" + sha256(json.dumps([ALGORITHM, inputs], sort_keys=True).encode()).hexdigest()[:16]
        )
