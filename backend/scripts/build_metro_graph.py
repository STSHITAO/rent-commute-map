"""Build local metro matrices from OSM subway route relations."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from math import inf, isfinite
from pathlib import Path
import json
import re
from tempfile import NamedTemporaryFile
import unicodedata

import numpy as np
import osmium

from backend.app.services.geo import distance_km


ROOT = Path(__file__).resolve().parents[2]
# Include Huaqiao on Shanghai Line 11 and Nanjing's regional metro extensions.
CITY_BOUNDS = {
    "shanghai": (120.85, 30.65, 122.10, 31.89),
    "nanjing": (118.27, 31.17, 119.36, 32.62),
}
CITY_NAMES = {"shanghai": "上海", "nanjing": "南京"}
MERGE_KM = 0.30
TRANSFER_KM = 0.25
TRANSFER_MINUTES = 4.5
Element = tuple[str, int]


@dataclass(frozen=True)
class Route:
    ref: str
    name: str
    operator: str
    roundtrip: bool
    members: tuple[tuple[Element, str], ...]

    @property
    def stops(self) -> tuple[Element, ...]:
        positions = tuple(key for key, role in self.members if role.startswith("stop"))
        if len(positions) >= 2:
            return positions
        return tuple(key for key, _ in self.members)


@dataclass(frozen=True)
class Stop:
    name: str
    point: tuple[float, float]


def station_name(name: str) -> str:
    name = unicodedata.normalize("NFKC", name)
    name = re.sub(r"\([^()]*\)", "", name)
    return re.sub(r"\s+", "", name).removesuffix("地铁站")


def chinese_name(tags) -> str:
    return next(
        (value for key in ("name:zh-Hans", "name:zh", "name") if (value := tags.get(key))),
        "",
    )


def latest_extract(source_dir: Path, prefix: str) -> Path:
    paths = [path for path in source_dir.glob(f"{prefix}*.osm.pbf") if path.is_file()]
    if not paths:
        raise FileNotFoundError(f"No {prefix}*.osm.pbf in {source_dir}")
    # Prefer Geofabrik's embedded snapshot date. Fall back to mtime for unversioned names.
    def priority(path: Path):
        stamp = re.search(r"-(\d{6}|\d{8})\.osm\.pbf$", path.name)
        return (
            (stamp[1][-6:] if stamp else ""),
            path.stat().st_mtime,
            path.name,
        )
    return max(paths, key=priority)


def read_extracts(paths: list[Path]):
    routes: dict[int, Route] = {}
    stop_areas: dict[Element, str] = {}
    for path in paths:
        for relation in osmium.FileProcessor(path, osmium.osm.RELATION):
            if relation.tags.get("route") == "subway":
                members = tuple(
                    ((member.type, member.ref), member.role)
                    for member in relation.members
                    if member.type in ("n", "w")
                    and member.role.startswith(("stop", "platform"))
                )
                if members:
                    routes.setdefault(
                        relation.id,
                        Route(
                            relation.tags.get("ref", ""),
                            chinese_name(relation.tags),
                            relation.tags.get("network") or relation.tags.get("operator", ""),
                            relation.tags.get("roundtrip") == "yes",
                            members,
                        ),
                    )
            elif relation.tags.get("public_transport") == "stop_area":
                name = station_name(chinese_name(relation.tags))
                if name:
                    for member in relation.members:
                        if member.type in ("n", "w") and member.role.startswith(("stop", "platform")):
                            stop_areas.setdefault((member.type, member.ref), name)

    wanted = {element for route in routes.values() for element, _ in route.members}
    ways: dict[int, tuple[str, tuple[int, ...]]] = {}
    wanted_nodes = {ref for kind, ref in wanted if kind == "n"}
    wanted_ways = {ref for kind, ref in wanted if kind == "w"}
    for path in paths:
        for way in osmium.FileProcessor(path, osmium.osm.WAY):
            if way.id in wanted_ways:
                nodes = tuple(dict.fromkeys(node.ref for node in way.nodes))
                ways.setdefault(way.id, (chinese_name(way.tags), nodes))
                wanted_nodes.update(nodes)

    nodes: dict[int, Stop] = {}
    for path in paths:
        for node in osmium.FileProcessor(path, osmium.osm.NODE):
            if node.id in wanted_nodes and node.location.valid():
                nodes.setdefault(
                    node.id, Stop(chinese_name(node.tags), (node.location.lon, node.location.lat))
                )

    stops = {}
    for key in sorted(wanted):
        kind, ref = key
        if kind == "n" and ref in nodes:
            name, point = nodes[ref].name, nodes[ref].point
        elif kind == "w" and ref in ways:
            name, refs = ways[ref]
            points = [nodes[node].point for node in refs if node in nodes]
            if not points:
                continue
            lon, lat = np.mean(points, axis=0)
            point = (float(lon), float(lat))
        else:
            continue
        name = station_name(name) or stop_areas.get(key, "")
        stops[key] = Stop(name, point)
    return list(routes.values()), stops


def _in_bounds(point: tuple[float, float], bounds: tuple[float, float, float, float]) -> bool:
    west, south, east, north = bounds
    lon, lat = point
    return west <= lon <= east and south <= lat <= north


def city_routes(city: str, routes: list[Route], stops: dict[Element, Stop]):
    bounds = CITY_BOUNDS[city]
    city_name = CITY_NAMES[city]
    selected = []
    for route in routes:
        # Neighboring systems reuse line numbers, notably Shanghai and Suzhou Line 11.
        if any(
            city_name != nearby_city and nearby_city in route.operator + route.name
            for nearby_city in ("上海", "南京", "苏州", "无锡", "常州", "南通", "徐州")
        ):
            continue
        known = [stops[key] for key in route.stops if key in stops]
        in_city = sum(_in_bounds(stop.point, bounds) for stop in known)
        if in_city >= 2 and (city_name in route.operator + route.name or in_city * 2 > len(known)):
            selected.append(route)
    return selected


def cluster_stations(stops: dict[Element, Stop]):
    """Group same-name route members when all members lie within 300 m of each other."""
    groups_by_name: dict[str, list[int]] = defaultdict(list)
    members: list[list[Stop]] = []
    index: dict[Element, int] = {}
    for key, stop in sorted(stops.items()):
        for group in groups_by_name[stop.name]:
            points = [other.point for other in members[group]]
            if (distance_km(stop.point, points) <= MERGE_KM).all():
                break
        else:
            group = len(members)
            members.append([])
            groups_by_name[stop.name].append(group)
        members[group].append(stop)
        index[key] = group

    stations = [
        Stop(group[0].name, tuple(np.mean([stop.point for stop in group], axis=0)))
        for group in members
    ]
    return stations, index


def _line_name(city: str, route: Route) -> str:
    if re.fullmatch(r"[A-Z]?\d+", route.ref, re.IGNORECASE):
        return f"{CITY_NAMES[city]}地铁{route.ref.upper()}号线"
    return re.split(r"[:：]", route.name, maxsplit=1)[0] or route.ref


def line_graph(city: str, routes: list[Route], stations: list[Stop], index: dict[Element, int]):
    coordinates = np.array([stop.point for stop in stations])
    distances = distance_km(coordinates[:, None, :], coordinates[None, :, :])
    line_states: list[dict[str, int]] = [{} for _ in stations]
    adjacency: list[dict[int, float]] = []

    def line_state(station: int, line: str) -> int:
        states = line_states[station]
        if line not in states:
            states[line] = len(adjacency)
            adjacency.append({})
        return states[line]

    for route in routes:
        line = _line_name(city, route)
        sequence = [index.get(key) for key in route.stops]
        if route.roundtrip:
            sequence.append(sequence[0])
        for origin, destination in zip(sequence, sequence[1:]):
            if origin is None or destination is None or origin == destination:
                continue
            source = line_state(origin, line)
            target = line_state(destination, line)
            distance = distances[origin, destination]
            minutes = float(distance * 60 / (50 if distance > 2.5 else 35) + 0.5)
            adjacency[source][target] = min(minutes, adjacency[source].get(target, inf))

    # Keep separate line states at a physical station so transfers retain their penalty.
    for origin, states in enumerate(line_states):
        for destination in range(origin, len(stations)):
            if (
                stations[origin].name != stations[destination].name
                and distances[origin, destination] > TRANSFER_KM
            ):
                continue
            for from_line, source in states.items():
                for to_line, target in line_states[destination].items():
                    if from_line != to_line:
                        adjacency[source][target] = TRANSFER_MINUTES
                        adjacency[target][source] = TRANSFER_MINUTES
    return adjacency, line_states


def station_matrix(adjacency: list[dict[int, float]], line_states: list[dict[str, int]]):
    matrix = []
    for origins in line_states:
        best = [inf] * len(adjacency)
        queue = [(0.0, source) for source in origins.values()]
        heapify(queue)
        for source in origins.values():
            best[source] = 0.0
        while queue:
            cost, source = heappop(queue)
            if cost > best[source]:
                continue
            for target, weight in adjacency[source].items():
                proposed = cost + weight
                if proposed < best[target]:
                    best[target] = proposed
                    heappush(queue, (proposed, target))

        row = []
        for destinations in line_states:
            cost = min(best[target] for target in destinations.values())
            row.append(round(cost, 4) if isfinite(cost) else None)
        matrix.append(row)
    return matrix


def component_sizes(matrix: list[list[float | None]]) -> list[int]:
    reachable = np.isfinite(np.asarray(matrix, dtype=float))
    linked = reachable | reachable.T
    remaining = set(range(len(matrix)))
    sizes = []
    while remaining:
        queue = [remaining.pop()]
        size = 0
        while queue:
            adjacent = remaining.intersection(np.flatnonzero(linked[queue.pop()]))
            remaining.difference_update(adjacent)
            queue.extend(adjacent)
            size += 1
        sizes.append(size)
    return sorted(sizes, reverse=True)


def build_city(city: str, routes: list[Route], stops: dict[Element, Stop], inputs: list[Path]):
    routes = city_routes(city, routes, stops)
    route_keys = {key for route in routes for key in route.stops}
    bounds = CITY_BOUNDS[city]
    chosen = {
        key: stop
        for key in route_keys
        if (stop := stops.get(key)) and stop.name and _in_bounds(stop.point, bounds)
    }
    if not chosen:
        raise ValueError(f"No named subway station was extracted for {city}.")
    stations, index = cluster_stations(chosen)
    adjacency, line_states = line_graph(city, routes, stations, index)
    usable = [index for index, states in enumerate(line_states) if states]
    if not usable:
        raise ValueError(f"No usable subway edges were extracted for {city}.")
    stations = [stations[index] for index in usable]
    line_states = [line_states[index] for index in usable]
    matrix = station_matrix(adjacency, line_states)
    components = component_sizes(matrix)
    lines = sorted({line for states in line_states for line in states})
    return {
        "city": city,
        "coord_type": "wgs84",
        "sources": [path.name for path in inputs],
        "stats": {
            "line_count": len(lines),
            "station_count": len(stations),
            "component_count": len(components),
            "component_sizes": components,
            "largest_component_share": components[0] / len(stations),
        },
        "lines": lines,
        "stations": [
            {"name": stop.name, "longitude": round(float(stop.point[0]), 7),
             "latitude": round(float(stop.point[1]), 7), "lines": sorted(states)}
            for stop, states in zip(stations, line_states, strict=True)
        ],
        "minutes": matrix,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=ROOT / "data" / "valhalla")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "data" / "processed")
    args = parser.parse_args()

    inputs = [latest_extract(args.source_dir, prefix) for prefix in ("shanghai", "jiangsu")]
    print("Reading local OSM extracts:", ", ".join(path.name for path in inputs), flush=True)
    routes, stops = read_extracts(inputs)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for city in CITY_BOUNDS:
        result = build_city(city, routes, stops, inputs)
        target = args.output_dir / f"metro_{city}.json"
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False, dir=args.output_dir, suffix=".tmp"
        ) as temporary:
            staged = Path(temporary.name)
            json.dump(result, temporary, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            temporary.write("\n")
        try:
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
        print(f"{city}: {json.dumps(result['stats'])}", flush=True)


if __name__ == "__main__":
    main()
