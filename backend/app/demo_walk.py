"""Local pedestrian access. Never keep a cache keyed by user workplaces."""

from collections import defaultdict
from math import cos, radians

import numpy as np
from scipy.sparse import bmat, csr_matrix
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree

from .services.geo import Point, distance_km, distances_km, wgs84_to_gcj02


class DemoWalks:
    model_parameters = None

    def __init__(self, cfg, network, path, max_snap_m, catalog, entrances):
        self.max_snap = max_snap_m
        self.max_minutes = cfg.access.home_index_max_minutes
        self.speed = cfg.access.walk_speed_kmh * 1000 / 60
        self.detour = cfg.access.detour_factor
        self.stations = tuple(s.point for s in network.stations)
        self.index = network.index
        self._homes = frozenset(catalog)
        self.by_point = {}
        with np.load(path, allow_pickle=False) as g:
            self.lat, self.lng = g["lat"], g["lng"]
            n = len(self.lat)
            a, b = g["src"].astype("int64"), g["dst"].astype("int64")
            lo, hi = np.minimum(a, b), np.maximum(a, b)
            unique = np.unique(lo * n + hi, return_index=True)[1]
            weights = csr_matrix((g["meters"][unique].astype(float), (lo[unique], hi[unique])), shape=(n, n))
        self.graph = weights.maximum(weights.T)
        _, self.components = connected_components(self.graph, directed=False)
        self.vertices = np.flatnonzero(np.bincount(self.components)[self.components] >= 100)
        self.scale = cos(radians(self.lat.mean()))
        self.tree = cKDTree(np.column_stack((self.lat[self.vertices], self.lng[self.vertices] * self.scale)))
        # Match only unique, named stop areas. Never connect two paid areas by proximity.
        by_name = defaultdict(list)
        for i, station in enumerate(network.stations):
            by_name[station.name].append(i)
        gates = defaultdict(list)
        for gate in entrances:
            ids = by_name.get(gate["area"], [])
            if len(ids) != 1 or gate.get("entrance") in {"exit", "no"} or gate.get("exit") == "no":
                continue
            i = ids[0]
            point = Point(lat=gate["lat"], lng=gate["lng"])
            gap = distance_km(point, self.stations[i]) * 1000
            node, d = self._snap(point)
            if gap <= 450 and d <= 75:
                gates[i].append((node, d, max(self.speed, gap), gate))
        self.endpoints = []
        self.group = []
        for i, station in enumerate(self.stations):
            for endpoint in gates[i] or [(*self._snap(station), 0, None)]:
                self.endpoints.append(endpoint)
                self.group.append(i)
        self.group = np.array(self.group)
        self.nodes, self.access_m, self.indoor_m = (
            np.array([e[i] for e in self.endpoints]) for i in range(3)
        )
        network.stats.update(
            entrances=sum(map(len, gates.values())),
            stations_with_entrances=sum(bool(v) for v in gates.values()),
        )

    def _snap(self, point):
        # Raw array order is local to the KD-tree adapter only.
        idx = self.tree.query([point.lat, point.lng * self.scale])[1]
        node = self.vertices[idx]
        p = Point(lat=self.lat[node], lng=self.lng[node])
        return node, distance_km(point, p) * 1000

    def prime(self):
        """Reverse one bounded search per station on the undirected pedestrian network."""
        homes = sorted(self._homes, key=lambda p: (p.lat, p.lng))
        if not homes:
            return
        n, count = self.graph.shape[0], len(self.stations)
        snaps = [self._snap(home) for home in homes]
        nodes, offsets = map(np.asarray, zip(*snaps))
        # A station can have several gates on the same vertex. Keep the cheapest, never sum them.
        edges = {}
        fallback = np.zeros(count, dtype=bool)
        for j, (vertex, access, indoor, _) in zip(self.group, self.endpoints):
            if access > self.max_snap:
                fallback[j] = True
            else:
                edges[j, vertex] = min(edges.get((j, vertex), np.inf), access + indoor)
        links = csr_matrix(
            (list(edges.values()), ([i for i, _ in edges], [v for _, v in edges])), shape=(count, n)
        )
        # No incoming links to virtual vertices. Gates cannot form pedestrian shortcuts.
        extended = bmat([[self.graph, None], [links, csr_matrix((count, count))]], format="csr")
        costs = np.full((len(homes), count), np.inf)
        for j, station in enumerate(self.stations):
            d = dijkstra(extended, indices=n + j, directed=True, limit=self.speed * self.max_minutes)
            applicable = offsets <= self.max_snap
            costs[applicable, j] = d[nodes[applicable]] + offsets[applicable]
            direct = distances_km(station, homes) * 1000
            missing = ~applicable | fallback[j]
            costs[missing, j] = np.minimum(costs[missing, j], direct[missing] * self.detour)
            costs[direct < 0.01, j] = 0
        costs /= self.speed
        self.by_point.update(zip(homes, costs))

    def _compute(self, point, limit, detail=None):
        direct = distances_km(point, self.stations) * 1000
        vertex, offset = self._snap(point)
        near = (offset <= self.max_snap) & (self.access_m <= self.max_snap)
        connected = self.components[self.nodes] == self.components[vertex]
        meters = np.full(len(self.group), np.inf)
        # Fallback estimates cover missing endpoint data, never disconnected components.
        meters[~near] = direct[self.group[~near]] * self.detour
        use = near & connected
        if use.any():
            costs = dijkstra(self.graph, indices=vertex, directed=True, limit=limit * self.speed)
            meters[use] = offset + costs[self.nodes[use]] + self.access_m[use] + self.indoor_m[use]
        shortest = np.full(len(direct), np.inf)
        np.minimum.at(shortest, self.group, meters)
        shortest[direct < 0.01] = 0
        if detail is None:
            return shortest / self.speed

        j = self.index[detail]
        if direct[j] < 0.01:
            return {"model": "station_center", "connector_m": 0}
        indices = np.flatnonzero(self.group == j)
        k = indices[np.argmin(meters[indices])]
        if not near[k]:
            return {"model": "detour_factor", "connector_m": None}
        gate = self.endpoints[k][3]
        info = {"model": "osm_foot_network", "connector_m": round(offset + self.access_m[k])}
        if gate:
            info.update(
                entrance_ref=gate["ref"],
                entrance_osm_id=gate["node"],
                entrance_point=wgs84_to_gcj02(Point(lat=gate["lat"], lng=gate["lng"])),
                station_access_minutes=self.indoor_m[k] / self.speed,
            )
        return info

    def walks(self, point, limit):
        if point not in self._homes or limit > self.max_minutes:
            return self._compute(point, limit)
        if point not in self.by_point:
            self.by_point[point] = self._compute(point, self.max_minutes)
        return self.by_point[point]

    def work_walks(self, point, limit):
        return self._compute(point, max(15.0, limit))

    def walk_hint(self, home, work):
        # A snapped route cannot verify gates, crossings or opening hours. Never rank it.
        a, d1 = self._snap(home)
        b, d2 = self._snap(work)
        if max(d1, d2) > self.max_snap or self.components[a] != self.components[b]:
            return None
        meters = dijkstra(self.graph, indices=a, directed=True, limit=5000)[b]
        return float((meters + d1 + d2) / self.speed) if np.isfinite(meters) else None

    def uses_fallback(self, point, station_id):
        idx = self.index[station_id]
        return distance_km(point, self.stations[idx]) >= 0.00001 and (
            self._snap(point)[1] > self.max_snap or (self.access_m[self.group == idx] > self.max_snap).all()
        )

    def describe(self, point, station_id, minutes):
        return self._compute(point, minutes + 0.01, detail=station_id)
