"""Measure adjacent stop distances on OSM rail geometry. No geocoding or web services."""

import json
import math
from collections import defaultdict
from heapq import heappop, heappush

import osmium

from backend.app.services.geo import Point, distance_km

from .build_city_demo import CONFIG, ROOT


def geometry(extracts, patterns):
    members = {}
    for path in extracts:
        processor = osmium.FileProcessor(path, osmium.osm.RELATION).with_filter(
            osmium.filter.IdFilter([int(p) for p in patterns])
        )
        for route in processor:
            members.setdefault(
                str(route.id),
                {m.ref for m in route.members if m.type == "w" and m.role in ("", "forward", "backward")},
            )
    ways = {}
    wanted = sorted(set().union(*members.values()))
    for path in extracts:
        for way in osmium.FileProcessor(path, osmium.osm.WAY).with_filter(osmium.filter.IdFilter(wanted)):
            ways.setdefault(way.id, [p.ref for p in way.nodes])
    nodes = {}
    wanted = sorted({v for shape in ways.values() for v in shape})
    for path in extracts:
        for n in osmium.FileProcessor(path, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(wanted)):
            if n.location.valid():
                nodes.setdefault(n.id, Point(lat=n.location.lat, lng=n.location.lon))
    for pattern, ids in members.items():
        adjacency = defaultdict(dict)
        for way in sorted(ids):
            points = ways.get(way, [])
            for a, b in zip(points, points[1:]):
                if a in nodes and b in nodes:
                    adjacency[a][b] = adjacency[b][a] = distance_km(nodes[a], nodes[b])
        yield pattern, adjacency


def length(adj, start, end):
    if not start or not end or any(not v["osm"].startswith("n:") for v in (start, end)):
        return None
    origin = int(start["osm"][2:])
    target = int(end["osm"][2:])
    best = {origin: 0.0}
    queue = [(0.0, origin)]
    while queue:
        cost, u = heappop(queue)
        if best[u] != cost:
            continue
        if u == target:
            return round(cost * 1000)
        for v, d in adj.get(u, {}).items():
            if cost + d < best.get(v, math.inf):
                best[v] = cost + d
                heappush(queue, (cost + d, v))
    return None


def main():
    config = json.loads(CONFIG.read_text(encoding="utf8"))
    lines = {c: json.loads((ROOT / f"{c}-lines.json").read_text(encoding="utf8")) for c in config["cities"]}
    rows = {r["pattern"]: r for city in lines.values() for r in city}
    result = {}
    for pattern, adj in geometry(config["extracts"], rows):
        stops = rows[pattern]["stops"]
        result[pattern] = [length(adj, a, b) for a, b in zip(stops, stops[1:])]
    for city, routes in lines.items():
        subset = {r["pattern"]: result[r["pattern"]] for r in routes}
        lengths = [v for series in subset.values() for v in series]
        print(city, "OSM measured track sections", sum(bool(v) for v in lengths), "/", len(lengths))
        (ROOT / f"{city}-meters.json").write_text(json.dumps(subset), encoding="utf8")


if __name__ == "__main__":
    main()
