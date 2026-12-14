"""Build a small public pedestrian graph for station access, in WGS84."""

import json

import numpy as np
import osmium

from backend.app.config.city_config import CityConfigRegistry
from backend.app.services.geo import Point, distance_km

from .build_city_demo import CONFIG, ROOT

WALKABLE = {
    "footway",
    "path",
    "pedestrian",
    "steps",
    "living_street",
    "track",
    "residential",
    "service",
    "tertiary",
    "unclassified",
    "secondary",
    "primary",
}
BLOCKED = {"no", "private", "customers", "military", "permit", "destination"}


def allowed(tags):
    foot = tags.get("foot")
    if foot in BLOCKED or tags.get("access") in BLOCKED and not foot:
        return False
    if tags.get("highway") in WALKABLE:
        return foot in {"yes", "designated"} or tags.get("sidewalk") != "no"
    return tags.get("highway") in {"cycleway", "primary_link", "secondary_link"} and foot in {
        "yes",
        "designated",
    }


def build(path, cfg, output):
    nodes, points = {}, []
    sources, targets, meters = [], [], []
    for way in (
        osmium.FileProcessor(path)
        .with_locations()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        .with_filter(osmium.filter.KeyFilter("highway"))
    ):
        if not allowed(way.tags):
            continue
        last = None
        for ref in way.nodes:
            if not ref.location.valid():
                last = None
                continue
            if ref.ref not in nodes:
                p = Point(lat=ref.location.lat, lng=ref.location.lon)
                if not cfg.contains_point(p):
                    last = None
                    continue
                nodes[ref.ref] = len(points)
                points.append(p)
            i = nodes[ref.ref]
            if last is not None and i != last:
                d = distance_km(points[last], points[i]) * 1000
                if d > 0:
                    sources.append(last)
                    targets.append(i)
                    meters.append(d)
            last = i
    if not meters:
        raise RuntimeError("Empty walking graph")
    np.savez_compressed(
        output,
        lat=[p.lat for p in points],
        lng=[p.lng for p in points],
        src=np.array(sources, dtype=np.int32),
        dst=np.array(targets, dtype=np.int32),
        meters=np.array(meters, dtype=np.float32),
    )
    print(cfg.city_id, len(nodes), "walking vertices", len(meters), "segments", flush=True)


def main():
    config = json.loads(CONFIG.read_text(encoding="utf8"))
    registry = CityConfigRegistry.load()
    for city, options in config["cities"].items():
        build(options["poi_extract"], registry[city], ROOT / f"{city}-walk.npz")


if __name__ == "__main__":
    main()
