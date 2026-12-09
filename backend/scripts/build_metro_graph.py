"""Build directed metro, residential access and local places artifacts from local inputs."""

import argparse
from collections import defaultdict
from dataclasses import asdict
from itertools import combinations
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from math import inf, isfinite
from pathlib import Path
import json
import re
from tempfile import NamedTemporaryFile
import unicodedata

import numpy as np

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfig, CityConfigRegistry
from backend.app.engine.metro_graph import Edge, MetroGraph, State, compute_predecessors
from backend.app.services.geo import Point, distance_km, distances_km


ROOT = Path(__file__).resolve().parents[2]
Element = tuple[str, int]


@dataclass(frozen=True)
class Route:
    ref: str
    name: str
    operator: str
    roundtrip: bool
    members: tuple[tuple[Element, str], ...]
    relation_id: str = ""
    direction_id: str = ""

    @property
    def stops(self) -> tuple[Element, ...]:
        positions = tuple(key for key, role in self.members if role.startswith("stop"))
        if len(positions) >= 2:
            return positions
        return tuple(key for key, _ in self.members)


@dataclass(frozen=True)
class Stop:
    name: str
    point: Point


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
    import osmium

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
                            str(relation.id),
                            relation.tags.get("to", ""),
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
                    node.id, Stop(chinese_name(node.tags), Point(lat=node.location.lat, lng=node.location.lon))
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
            point = Point(lat=np.mean([item.lat for item in points]), lng=np.mean([item.lng for item in points]))
        else:
            continue
        name = station_name(name) or stop_areas.get(key, "")
        stops[key] = Stop(name, point)
    return list(routes.values()), stops


def _stop_id(key: Element) -> str:
    return f"{key[0]}:{key[1]}"


def _network_name(value: str) -> str:
    return re.sub(r"[\s_-]", "", unicodedata.normalize("NFKC", value).casefold())


def _select_routes(config: CityConfig, routes, stops):
    aliases = {_network_name(value) for value in config.metro_build.network_ids}
    aliases.add(_network_name(config.display_name + "地铁"))
    for route in routes:
        known = [stops[key] for key in route.stops if key in stops]
        operator = _network_name(route.operator)
        title = _network_name(re.split(r"[:：]", route.name, maxsplit=1)[0])
        labeled_network = operator in aliases or (
            not operator and any(
                title.startswith(alias + _network_name(route.ref)) for alias in aliases if route.ref
            )
        )
        if labeled_network and sum(config.contains_point(stop.point) for stop in known) >= 2:
            yield route


def _stations(config, stops, evidence):
    stations, index, groups = {}, {}, []
    for row in evidence.get("station_groups", []):
        members = row["stop_ids"]
        station_id = row["station_id"]
        if (
            not station_id or station_id in stations or not row["evidence_id"]
            or not members or len(set(members)) != len(members)
            or any(key not in stops or key in index for key in members)
        ):
            raise ValueError("Invalid or overlapping physical station evidence")
        points = [stops[key].point for key in members]
        if any(distance_km(first, second) * 1000 > config.metro_build.station_merge_max_m
               for first, second in combinations(points, 2)):
            raise ValueError(f"Physical station evidence {row['evidence_id']} exceeds merge distance")
        point = Point(lat=float(np.mean([point.lat for point in points])), lng=float(np.mean([point.lng for point in points])))
        stations[station_id] = _station(station_id, row.get("name", stops[members[0]].name), point)
        index.update(dict.fromkeys(members, station_id))
        groups.append(row)
    for key, stop in sorted(stops.items()):
        if key not in index:
            if key in stations:
                raise ValueError("Physical station ID collides with an ungrouped OSM stop")
            index[key] = key
            stations[key] = _station(key, stop.name, stop.point)
    return stations, index, groups


def _station(station_id, name, point):
    return {"station_id": station_id, "name": name, "point": asdict(point), "operating": True}


def _transfer_edges(config, stops, groups, evidence, states_at_stop):
    edges = {}
    passages = []
    for group in groups:
        if "walk_minutes" not in group and "wait_minutes" not in group:
            continue
        # A curated station association only authorizes transfers when durations are supplied.
        for first in group["stop_ids"]:
            for second in group["stop_ids"]:
                passages.append({**group, "from_stop_id": first, "to_stop_id": second, "bidirectional": False})
    for row in evidence.get("transfers", []):
        passages.append(row)
        if row.get("bidirectional", False):
            passages.append({**row, "from_stop_id": row["to_stop_id"], "to_stop_id": row["from_stop_id"]})
    for row in passages:
        first, second = row["from_stop_id"], row["to_stop_id"]
        if first not in stops or second not in stops:
            raise ValueError("Transfer references an unknown OSM stop")
        meters = distance_km(stops[first].point, stops[second].point) * 1000
        if meters > config.metro_build.transfer_max_m:
            raise ValueError(f"Transfer evidence {row['evidence_id']} exceeds transfer distance")
        walk, wait = row["walk_minutes"], row["wait_minutes"]
        for source in states_at_stop[first]:
            for target in states_at_stop[second]:
                if source.service_pattern_id == target.service_pattern_id:
                    continue
                edge_id = f"transfer:{source.state_id}:{target.state_id}:{row['evidence_id']}"
                edge = Edge(edge_id, source.state_id, target.state_id, "transfer", walk + wait,
                            row["evidence_id"], walk_minutes=walk, wait_minutes=wait)
                if edge_id in edges and edges[edge_id] != edge:
                    raise ValueError("Conflicting transfer evidence")
                edges[edge_id] = edge
    return edges.values()


def component_sizes(matrix):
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


def select_city_inputs(config: CityConfig, routes, raw_stops):
    routes = list(_select_routes(config, routes, raw_stops))
    stops = {
        _stop_id(key): raw_stops[key] for route in routes for key in route.stops
        if key in raw_stops and raw_stops[key].name and config.contains_point(raw_stops[key].point)
    }
    return routes, stops


def line_id(route):
    return route.ref or re.split(r"[:：]", route.name, maxsplit=1)[0]


def build_city(config: CityConfig, routes, raw_stops, evidence, version: str, inputs=()):
    if evidence.get("schema_version") != 1 or evidence.get("city") != config.city_id:
        raise ValueError("Expected finalized transfer evidence with a matching schema and city")
    routes, stops = select_city_inputs(config, routes, raw_stops)
    stations, index, groups = _stations(config, stops, evidence)
    states, edges = {}, []
    states_at_stop = defaultdict(list)
    scopes = evidence.get("fare_scopes", {})
    for route in sorted(routes, key=lambda row: row.relation_id):
        pattern = route.relation_id
        if not pattern:
            raise ValueError("A directed service pattern needs a stable relation ID")
        line = line_id(route)
        if not line:
            raise ValueError(f"Unnamed OSM route {pattern}")
        sequence = [_stop_id(key) for key in route.stops]
        pattern_states = []
        first_station = index.get(sequence[0])
        closes_loop = bool(first_station and index.get(sequence[-1]) == first_station)
        for position, key in enumerate(sequence):
            station_id = index.get(key)
            previous = pattern_states[-1] if pattern_states else None
            if station_id is None:
                pattern_states.append(None)
            elif previous and previous.station_id == station_id:
                if previous not in states_at_stop[key]:
                    states_at_stop[key].append(previous)
            elif position == len(sequence) - 1 and closes_loop and pattern_states:
                first = pattern_states[0]
                if first not in states_at_stop[key]:
                    states_at_stop[key].append(first)
                pattern_states.append(first)
            else:
                state = State(f"{pattern}:{position}", station_id, line, route.direction_id or pattern, pattern)
                states[state.state_id] = state
                states_at_stop[key].append(state)
                pattern_states.append(state)
        if route.roundtrip and not closes_loop:
            pattern_states.append(pattern_states[0])
        for source, target in zip(pattern_states, pattern_states[1:]):
            if source is None or target is None or source.station_id == target.station_id:
                continue
            first = Point(**stations[source.station_id]["point"])
            second = Point(**stations[target.station_id]["point"])
            distance = distance_km(first, second)
            metro = config.metro_build
            speed = metro.speeds_kmh.outer if distance > metro.outer_min_km else metro.speeds_kmh.urban
            edges.append(Edge(
                f"ride:{source.state_id}:{target.state_id}", source.state_id, target.state_id, "ride",
                distance * 60 / speed + metro.dwell_minutes, "osm:relation:" + pattern, scopes.get(pattern),
            ))
    if not edges:
        raise ValueError(f"No usable subway edges for {config.city_id}")
    edges.extend(_transfer_edges(config, stops, groups, evidence, states_at_stop))
    axis = sorted(states)
    times, terminals, prefixes = compute_predecessors(axis, edges)
    artifact = {
        "schema_version": 2, "city": config.city_id, "version": version, "coord_type": "wgs84",
        "sources": [path.name for path in inputs],
        "stations": [stations[key] for key in sorted(stations)],
        "states": [asdict(states[key]) for key in axis],
        "edges": [asdict(edge) for edge in sorted(edges, key=lambda edge: edge.edge_id)],
        "state_ids": axis, "time_matrix": times, "predecessor_edge": terminals,
        "intermediate_predecessor_edge": prefixes,
    }
    ordered_stations = sorted(stations)
    graph = MetroGraph(artifact, ordered_stations)
    matrix = graph.station_minutes(ordered_stations)
    components = component_sizes(matrix)
    lines = sorted({state.line_id for state in states.values()})
    artifact["lines"] = lines
    artifact["stats"] = {
        "line_count": len(lines), "station_count": len(stations),
        "component_count": len(components), "component_sizes": components,
        "largest_component_share": components[0] / len(stations),
    }
    return artifact


def build_access(config, metro, catalog, version, walk_model_version):
    if catalog["city"] != config.city_id or not catalog["catalog_version"]:
        raise ValueError("Wrong city or missing catalog version for access index")
    stations = [row for row in metro["stations"] if row["operating"]]
    points = [Point(**row["point"]) for row in stations]
    homes = {}
    factor = config.access.detour_factor * 60 / config.access.walk_speed_kmh
    for home in catalog["communities"]:
        key = home["community_id"]
        if key in homes:
            raise ValueError("Duplicate community ID in the catalog")
        walks = distances_km(Point(**home["point"]), points) * factor
        homes[key] = [
            {"station_id": station["station_id"], "walk_minutes": float(minutes), "estimate_status": "static_estimate"}
            for station, minutes in zip(stations, walks, strict=True) if minutes <= config.access.home_index_max_minutes
        ]
    return {
        "schema_version": 1, "city": config.city_id, "version": version, "access_version": version,
        "metro_version": metro["version"], "catalog_version": catalog["catalog_version"],
        "walk_model_version": walk_model_version, "index_max_minutes": config.access.home_index_max_minutes,
        "walk_model_parameters": {
            "walk_speed_kmh": config.access.walk_speed_kmh, "detour_factor": config.access.detour_factor,
        },
        "homes": homes,
    }


def build_places(config, metro, public, version):
    items = [
        {"place_id": "station:" + row["station_id"], "name": row["name"], "aliases": [],
         "point": row["point"], "type": "station", "district": None}
        for row in metro["stations"] if row["operating"]
    ]
    for item in public:
        Point(**item["point"])
        items.append({key: item[key] for key in ("place_id", "name", "aliases", "point", "type", "district")})
    if len({row["place_id"] for row in items}) != len(items):
        raise ValueError("Place IDs must be unique")
    return {"schema_version": 1, "city": config.city_id, "version": version, "items": items}


def write_artifact(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", delete=False, dir=target.parent, suffix=".tmp") as source:
        staged = Path(source.name)
    try:
        with staged.open("w", encoding="utf-8") as source:
            json.dump(data, source, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            source.write("\n")
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--source-dir", type=Path, default=ROOT / "data" / "valhalla")
    parser.add_argument("--input", nargs="+", type=Path, help="Explicit local OSM extracts")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "data" / "processed")
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--access-version")
    parser.add_argument("--walk-model-version")
    parser.add_argument("--public-places", type=Path)
    args = parser.parse_args()
    if any((args.catalog, args.access_version, args.walk_model_version)) and not all(
        (args.catalog, args.access_version, args.walk_model_version)
    ):
        parser.error("Access output requires --catalog, --access-version and --walk-model-version")
    config = CityConfigRegistry.load(args.config_dir).get(args.city)
    if config is None:
        parser.error("Unknown city")
    evidence_dir = (args.evidence_dir or args.config_dir).resolve()
    evidence_file = (evidence_dir / config.metro_build.transfer_evidence).resolve()
    if not evidence_file.is_relative_to(evidence_dir):
        parser.error("Transfer evidence path escapes its configured directory")
    evidence = read_json(evidence_file)
    files = args.input or [latest_extract(args.source_dir, prefix) for prefix in config.metro_build.extract_ids]
    routes, stops = read_extracts(files)
    metro = build_city(config, routes, stops, evidence, args.version, files)
    places = build_places(config, metro, read_json(args.public_places) if args.public_places else [], args.version)
    access = build_access(
        config, metro, read_json(args.catalog), args.access_version, args.walk_model_version,
    ) if args.catalog else None
    write_artifact(args.output_dir / f"metro_{args.city}.json", metro)
    write_artifact(args.output_dir / f"places_{args.city}.json", places)
    if access:
        write_artifact(args.output_dir / f"access_{args.city}.json", access)
    print(json.dumps(metro["stats"], ensure_ascii=False))


if __name__ == "__main__":
    main()
