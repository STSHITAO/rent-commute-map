"""Research-only directed transit network. No approved fares or transfers are created."""

from collections import defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isclose, isfinite
from typing import Literal

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from .config.city_config import calculate_stepped_fare_fen
from .engine.interfaces import FareQuote, RoutingUnavailable
from .engine.metro_graph import Edge, State
from .engine.metro_provider import MetroNetwork, MetroProvider, Station
from .services.geo import Point, distance_km


@dataclass(frozen=True)
class EstimatedFare:
    fare_fen: int
    evidence_id: str
    status: Literal["estimated"] = "estimated"


def _stations(lines, cfg, options):
    """Group only nearby, identically named stops. Split paid-area exceptions."""
    clusters = defaultdict(list)
    mapping = {}
    for line in lines:
        for stop in line["stops"]:
            if not stop:
                continue
            name = options.get("station_names", {}).get(stop["name"], stop["name"])
            separate = name in options["exclude_transfers"] or line["line"] in options.get(
                "split_lines", {}
            ).get(name, [])
            key = name, line["line"] if separate else ""
            limit = 500 if name in options.get("long_transfers", []) else cfg.metro_build.transfer_max_m
            p = Point(lat=stop["lat"], lng=stop["lng"])
            groups = clusters[key]
            idx = next(
                (
                    i
                    for i, group in enumerate(groups)
                    if all(distance_km(p, q) * 1000 <= limit for q in group.values())
                ),
                len(groups),
            )
            if idx == len(groups):
                groups.append({})
            groups[idx][stop["osm"]] = p
            mapping[line["pattern"], stop["osm"]] = (key, idx)

    stations, identities = [], {}
    for key, groups in sorted(clusters.items()):
        for idx, group in enumerate(groups):
            identity = f"{cfg.city_id}-" + sha256(repr((key, sorted(group))).encode()).hexdigest()[:16]
            identities[key, idx] = identity
            p = Point(
                lat=np.mean([p.lat for p in group.values()]), lng=np.mean([p.lng for p in group.values()])
            )
            stations.append(Station(identity, key[0], p))
    return tuple(stations), {k: identities[v] for k, v in mapping.items()}


def _sparse(n, entries):
    # No parallel matrix entries. Summing duplicate edges would inflate travel costs.
    if not entries:
        raise ValueError("No edges")
    return csr_matrix(
        (list(entries.values()), ([i for i, _ in entries], [j for _, j in entries])),
        shape=(n, n),
        dtype=float,
    )


def run_minutes(lines, meters, settings, line, origin, destination):
    """Return unscaled ride time for one same-train span in travel order."""
    for route in lines:
        if route["line"] != line:
            continue
        names = [s["name"] if s else None for s in route["stops"]]
        if origin in names and destination in names and names.index(origin) < names.index(destination):
            section = meters[route["pattern"]][names.index(origin) : names.index(destination)]
            return sum(ride_time(m / 1000, settings) for m in section)
    raise ValueError(f"Timetable span unavailable on line {line}")


def ride_time(km, settings):
    speed = settings.speeds_kmh.outer if km > settings.outer_min_km else settings.speeds_kmh.urban
    return km * 60 / speed + settings.dwell_minutes


class DemoGraph:
    """Use one virtual start per station. Each ride state belongs to a single OSM direction."""

    def __init__(self, cfg, rows, meters, options, transfer_walk_min):
        self.cfg = cfg
        lines = sorted(
            (r for r in rows if r["pattern"] not in options["exclude_patterns"]), key=lambda r: r["pattern"]
        )
        self.stations, stop_map = _stations(lines, cfg, options)
        self.index = {s.station_id: i for i, s in enumerate(self.stations)}
        (self.scope,) = cfg.fare.covered_scope_ids
        self.states = {}
        self.edges = {}
        self.by_station = defaultdict(list)
        points = {}
        distances = {}
        settings = cfg.metro_build
        self.factors = {}
        for line, samples in options.get("line_time_samples", {}).items():
            base = sum(run_minutes(lines, meters, settings, line, a, b) for a, b, _ in samples["runs"])
            scale = sum(t for _, _, t in samples["runs"]) / base
            if not 0.6 <= scale <= 1.5:
                raise ValueError("Check the service pattern and reference timetable")
            self.factors[line] = scale
        for row in lines:
            pattern = row["pattern"]
            stops = row["stops"]
            lengths = meters[pattern]
            if len(lengths) != len(stops) - 1:
                raise ValueError("Mismatched track extract. Rebuild track lengths.")
            direction = row["name"].split("：")[-1] if row["loop"] else row["direction"] or pattern
            previous = first = None
            for i, stop in enumerate(stops):
                if not stop:
                    previous = None
                    continue
                station = stop_map[pattern, stop["osm"]]
                if previous and previous.station_id == station:
                    continue
                if i == len(stops) - 1 and first and first.station_id == station:
                    state = first
                else:
                    sid = f"{pattern}:{i}"
                    state = State(sid, station, row["line"], direction, pattern)
                    points[sid] = Point(lat=stop["lat"], lng=stop["lng"])
                    self.states[sid] = state
                    self.by_station[station].append(state)
                    if i == 0:
                        first = state
                if previous:
                    length = lengths[i - 1]
                    if not length or length <= 0:
                        raise ValueError(f"Missing measured track length {pattern}/{i}")
                    a, b = previous.state_id, state.state_id
                    km = length / 1000
                    minutes = ride_time(km, settings) * self.factors.get(row["line"], 1.0)
                    self.edges[a, b] = Edge(
                        f"ride:{a}:{b}", a, b, "ride", minutes, "osm:relation:" + pattern, self.scope
                    )
                    pair = self.index[previous.station_id], self.index[station]
                    distances[pair] = min(distances.get(pair, length), length)
                previous = state
        for group in self.by_station.values():
            for start in group:
                for end in group:
                    if start.service_pattern_id == end.service_pattern_id:
                        continue
                    # Different termini on one line can require changing trains at a branch.
                    if start.line_id == end.line_id and start.direction_id == end.direction_id:
                        continue
                    a, b = start.state_id, end.state_id
                    walk = max(
                        transfer_walk_min,
                        distance_km(points[a], points[b])
                        * cfg.access.detour_factor
                        * 60
                        / cfg.access.walk_speed_kmh,
                    )
                    wait = settings.initial_wait_minutes
                    self.edges[a, b] = Edge(
                        f"transfer:{a}:{b}",
                        a,
                        b,
                        "transfer",
                        walk + wait,
                        "demo:same-station-estimate",
                        None,
                        walk,
                        wait,
                    )

        n = len(self.stations)
        self.axis = sorted(self.states)
        ids = {state: i for i, state in enumerate(self.axis)}
        offset = len(ids)
        weight = {(ids[a], ids[b]): edge.minutes for (a, b), edge in self.edges.items()}
        for sid, state in self.states.items():
            weight[offset + self.index[state.station_id], ids[sid]] = 0.0
        times, self.parent = dijkstra(
            _sparse(n + offset, weight),
            indices=np.arange(offset, offset + n),
            directed=True,
            return_predecessors=True,
        )
        self.minutes = np.full((n, n), np.inf)
        self.arrival = np.full((n, n), -1, dtype=int)
        for station_id, group in self.by_station.items():
            j = self.index[station_id]
            choices = np.array(sorted(ids[state.state_id] for state in group))
            targets = choices[np.argmin(times[:, choices], axis=1)]
            self.arrival[:, j] = targets
            self.minutes[:, j] = times[np.arange(n), targets]
        self.minutes.flags.writeable = False
        # This independent matrix minimizes track meters, not travel time.
        self.meters = dijkstra(_sparse(n, distances), directed=True)
        self.stats = dict(
            stations=n,
            lines=len({r["line"] for r in lines}),
            patterns=len(lines),
            ride_edges=sum(v.kind == "ride" for v in self.edges.values()),
            transfer_stations=sum(len({s.line_id for s in g}) > 1 for g in self.by_station.values()),
            unreachable_pairs=int(np.isinf(self.minutes).sum()),
        )

    def paths(self, board, alight, best_minutes):
        i, j = self.index[board], self.index[alight]
        if i == j or not isfinite(best_minutes) or self.minutes[i, j] != best_minutes:
            return []
        node, path = self.arrival[i, j], []
        while 0 <= node < len(self.axis):
            prev = self.parent[i, node]
            if 0 <= prev < len(self.axis):
                path.append(self.edges[self.axis[prev], self.axis[node]])
            node = prev
        path.reverse()
        if (
            node != len(self.axis) + i
            or not path
            or path[0].kind != "ride"
            or path[-1].kind != "ride"
            or not isclose(sum(e.minutes for e in path), best_minutes)
        ):
            raise RoutingUnavailable("Broken route predecessor")
        return [(self.scope, tuple(path))]

    def lookup_fare(self, board_station_id, alight_station_id, fare_scope_id):
        if fare_scope_id != self.scope:
            return FareQuote()
        m = self.meters[self.index[board_station_id], self.index[alight_station_id]]
        if not isfinite(m) or m <= 0:
            return FareQuote()
        return EstimatedFare(
            calculate_stepped_fare_fen(round(m), self.cfg.fare),
            f"demo:{self.cfg.fare.policy_id}:osm:{round(m)}m",
        )

    def network(self, version):
        return MetroNetwork(
            self.cfg.city_id, self.stations, self.minutes, self.stats, self.scope, self, version
        )


class DemoProvider(MetroProvider):
    def __init__(self, graph, walks, version):
        super().__init__(graph.network(version), graph.cfg, fare_provider=graph, access_index=walks)

    def _work_walks(self, work, limit):
        return self.access.work_walks(work, limit)

    def evaluate_many(self, homes, work, **kwargs):
        results = super().evaluate_many(homes, work, **kwargs)
        # Opaque key bound to this path, version and both endpoints without storing a request.
        for i, result in enumerate(results):
            if result.route:
                key = (self.network.version, homes[i], work, result.route.route_id)
                token = "metro:" + sha256(repr(key).encode()).hexdigest()[:24]
                results[i] = replace(result, route=replace(result.route, route_id=token))
        return results
