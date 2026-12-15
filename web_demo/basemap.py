"""Build small offline OSM basemaps from the same WGS84 extracts as the demo.

Run once from the repository root. There are no tile servers or network calls.
Coordinates are rounded and simplified only at this GeoJSON display boundary.
"""

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

import osmium

ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright"
HIGHWAYS = {
    "motorway": "arterial",
    "trunk": "arterial",
    "primary": "arterial",
    "secondary": "road",
    "tertiary": "street",
    "residential": "street",
    "unclassified": "street",
}
AREAS = {
    ("natural", "water"): "water",
    ("waterway", "riverbank"): "water",
    ("landuse", "reservoir"): "water",
    ("leisure", "park"): "park",
    ("leisure", "garden"): "park",
    ("leisure", "nature_reserve"): "park",
    ("natural", "wood"): "park",
    ("landuse", "forest"): "park",
}
PLACES = ("city", "district", "town", "suburb", "quarter", "island")
TAGS = [
    *AREAS,
    *(("highway", key) for key in HIGHWAYS),
    *(("place", key) for key in PLACES),
    ("waterway", "river"),
    ("waterway", "canal"),
]


def feature(kind, name, geometry, coordinates):
    props = {"kind": kind}
    if name:
        props["name"] = name
    return {
        "type": "Feature",
        "properties": props,
        "geometry": {"type": geometry, "coordinates": coordinates},
    }


def coordinates(nodes):
    result = []
    for node in nodes:
        p = node.location
        if not p.valid():
            return []
        xy = (round(p.lon, 5), round(p.lat, 5))
        if not result or xy != result[-1]:
            result.append(xy)
    return result


def simplify(points, meters):
    """Douglas-Peucker in the local plane, keeping exact end points."""
    if len(points) < 3:
        return points
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        left, right = stack.pop()
        x, y = points[left]
        dx = (points[right][0] - x) * 95000
        dy = (points[right][1] - y) * 111000
        norm = dx * dx + dy * dy or 1
        peak, split = meters * meters, None
        for i in range(left + 1, right):
            px, py = (points[i][0] - x) * 95000, (points[i][1] - y) * 111000
            t = max(0, min(1, (px * dx + py * dy) / norm))
            distance = (px - dx * t) ** 2 + (py - dy * t) ** 2
            if distance > peak:
                peak, split = distance, i
        if split is not None:
            keep.add(split)
            stack.extend(((left, split), (split, right)))
    return [points[i] for i in sorted(keep)]


def join_ways(lines):
    """Join adjacent fragments of one street only at unambiguous endpoints."""
    ends = defaultdict(list)
    for index, line in enumerate(lines):
        ends[line[0]].append(index)
        ends[line[-1]].append(index)
    used = set()
    for i, line in enumerate(lines):
        if i in used:
            continue
        used.add(i)
        path = line.copy()
        for _ in range(2):
            while len(ends[path[-1]]) == 2:
                nxt = next((j for j in ends[path[-1]] if j not in used), None)
                if nxt is None:
                    break
                used.add(nxt)
                part = lines[nxt]
                path.extend(part[1:] if part[0] == path[-1] else part[-2::-1])
            path.reverse()
        yield path


def polygon_area(ring):
    return abs(sum(x * v - y * u for (x, y), (u, v) in zip(ring, ring[1:]))) * 95000 * 111000 / 2


def build(source, anchors):
    cx = median(a["lng"] for a in anchors)
    cy = median(a["lat"] for a in anchors)
    km_x = 111 * math.cos(math.radians(cy))

    def km(x, y):
        return max(abs(x - cx) * km_x, abs(y - cy) * 111)

    features, lines = [], defaultdict(list)
    reader = (
        osmium.FileProcessor(source)
        .with_areas(osmium.filter.TagFilter(*AREAS))
        .with_filter(osmium.filter.TagFilter(*TAGS))
    )
    for obj in reader:
        tags = obj.tags
        name = tags.get("name:zh") or tags.get("name", "")
        if obj.is_node():
            place = tags.get("place")
            if place not in PLACES or not name or len(name) > 10:
                continue
            if km(obj.location.lon, obj.location.lat) > 40:
                continue
            # Several industrial parks are tagged as suburbs ending in 区.
            kind = "district" if place in ("city", "district") and name.endswith("区") else "neighborhood"
            if place == "city" and kind != "district":
                continue
            features.append(
                feature(kind, name, "Point", [round(obj.location.lon, 5), round(obj.location.lat, 5)])
            )
        elif obj.is_way():
            hwy = tags.get("highway")
            kind = HIGHWAYS.get(hwy)
            if tags.get("waterway") in ("river", "canal"):
                kind = "river"
            if not kind or tags.get("area") == "yes" or len(obj.nodes) < 2:
                continue
            radius = 14 if hwy in ("residential", "unclassified") else (26 if kind == "street" else 42)
            p = obj.nodes[0].location
            if not p.valid() or km(p.lon, p.lat) > radius + (25 if kind == "river" else 4):
                continue
            points = coordinates(obj.nodes)
            if len(points) >= 2 and any(km(x, y) <= radius for x, y in points):
                lines[kind, name].append(points)
        elif obj.is_area():
            kind = next((k for (tag, value), k in AREAS.items() if tags.get(tag) == value), None)
            if not kind:
                continue
            for ring in obj.outer_rings():
                p = ring[0].location
                if not p.valid() or (len(ring) < 200 and km(p.lon, p.lat) > 48):
                    continue
                pts = coordinates(ring)
                if len(pts) < 4:
                    continue
                distance = min(km(x, y) for x, y in pts)
                if distance > 42 or polygon_area(pts) < (6000 if distance < 18 else 65000):
                    continue
                tolerance = 6 if distance < 18 else 18
                shell = simplify(pts, tolerance)
                if len(shell) < 4:
                    continue
                rings = [shell]
                for inner in obj.inner_rings(ring):
                    hole = simplify(coordinates(inner), tolerance)
                    if len(hole) >= 4 and polygon_area(hole) > 4000:
                        rings.append(hole)
                features.append(feature(kind, name, "Polygon", rings))

    for (kind, name), parts in lines.items():
        for points in join_ways(parts):
            distance = min(km(x, y) for x, y in points)
            result = simplify(points, 5 if distance <= 18 else 16)
            if len(result) >= 4 or (len(result) >= 2 and result[0] != result[1]):
                features.append(feature(kind, name, "LineString", result))
    return features


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent)
    parser.add_argument("--city")
    opts = parser.parse_args()
    cities = json.loads(Path("config/city_demo.json").read_text(encoding="utf8"))["cities"]
    anchors = json.loads(Path("config/collection/catchment_centers.json").read_text(encoding="utf8"))[
        "cities"
    ]
    opts.out.mkdir(parents=True, exist_ok=True)
    for city, cfg in cities.items():
        if opts.city and opts.city != city:
            continue
        print("Reading", city, flush=True)
        items = build(cfg["poi_extract"], anchors[city])
        points = []
        for item in items:
            shape = item["geometry"]
            coords = shape["coordinates"]
            if shape["type"] == "Point":
                points.append(coords)
            elif shape["type"] == "Polygon":
                points.extend(coords[0])
            else:
                points.extend(coords)
        x, y = zip(*points)
        data = {
            "type": "FeatureCollection",
            "attribution": ATTRIBUTION,
            "bbox": [min(x), min(y), max(x), max(y)],
            "features": items,
        }
        path = opts.out / (city + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
        print(city, path.stat().st_size, Counter(row["properties"]["kind"] for row in items), flush=True)


if __name__ == "__main__":
    main()
