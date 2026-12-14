"""Metro access enumeration and fastest-valid route selection for station time matrices."""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from ..config.city_config import CityConfig
from ..services.geo import Point, distance_matrix_km, distances_km
from .interfaces import (
    DirectWalkResult, DirectWalkVerifier, FareProvider, FareQuote, RouteOption, RouteResult,
    RouteSegment, RoutingUnavailable,
)

from .metro_graph import MetroGraph


@dataclass(frozen=True, slots=True)
class Station:
    station_id: str
    name: str
    point: Point
    operating: bool = True


@dataclass(frozen=True, slots=True)
class MetroNetwork:
    city: str
    stations: tuple[Station, ...]
    minutes: NDArray[np.float64]
    stats: dict
    fare_scope_id: str | None = None
    graph: MetroGraph | None = None
    version: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(station.name for station in self.stations)

    @property
    def points(self) -> tuple[Point, ...]:
        return tuple(station.point for station in self.stations)

    @classmethod
    def load(cls, path: Path) -> "MetroNetwork":
        with path.open(encoding="utf-8-sig") as source:
            data = json.load(source)
        if data["coord_type"] != "wgs84":
            raise ValueError("Expected a WGS-84 metro matrix")
        stations = tuple(_read_station(data["city"], row) for row in data["stations"])
        if not stations or len({station.station_id for station in stations}) != len(stations):
            raise ValueError("Metro station IDs must be unique")
        if "schema_version" in data:
            if data["schema_version"] != 2 or not data["version"]:
                raise ValueError("Unsupported metro graph schema or version")
            ids = [station.station_id for station in stations]
            graph = MetroGraph(data, ids)
            return cls(
                data["city"], stations, graph.station_minutes(ids), data["stats"],
                graph=graph, version=data["version"],
            )
        raw = data["minutes"]
        if any(
            value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0)
            for row in raw for value in row
        ):
            raise ValueError("Invalid stored metro duration")
        minutes = np.array(raw, dtype=float)
        if minutes.shape != (len(stations), len(stations)) or not (minutes.diagonal() == 0).all():
            raise ValueError("Invalid metro matrix dimensions or diagonal")
        minutes[np.isnan(minutes)] = np.inf
        minutes.flags.writeable = False
        fare_scope = data.get("fare_scope_id")
        if fare_scope is not None and (not isinstance(fare_scope, str) or not fare_scope):
            raise ValueError("Invalid matrix fare scope")
        return cls(data["city"], stations, minutes, data["stats"], fare_scope)

    def nearest_station(self, point: Point) -> tuple[int, float]:
        """Return the nearest physical station and km for legacy catalog ETL."""
        distances = distances_km(point, self.points)
        index = int(np.argmin(distances))
        return index, float(distances[index])


def _read_station(city: str, row: dict) -> Station:
    raw = row.get("point", {})
    point = Point(lat=raw.get("lat", row.get("latitude")), lng=raw.get("lng", row.get("longitude")))
    station_id = row.get("station_id")
    if station_id is None:
        # Match the station identifiers already used by the local catalog.
        identity = json.dumps([row["name"], point.lng, point.lat], ensure_ascii=False, separators=(",", ":"))
        station_id = f"{city}-{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
    if not isinstance(station_id, str) or not station_id or not isinstance(row["name"], str):
        raise ValueError("Invalid metro station identity")
    operating = row.get("operating", True)
    if type(operating) is not bool:
        raise ValueError("Expected a station operating flag")
    return Station(station_id, row["name"], point, operating)


class ResidentialAccessIndex:
    def __init__(self, data, network, catalog_rows):
        station_indices = {
            station.station_id: index for index, station in enumerate(network.stations) if station.operating
        }
        self.max_minutes = data["index_max_minutes"]
        self.size = len(network.stations)
        self.model_parameters = data.get("walk_model_parameters")
        self.by_point = {}
        indexed = data["homes"]
        for row in catalog_rows:
            home_id = row["community_id"]
            if row["catalog_version"] != data["catalog_version"]:
                raise ValueError("Residential access and community catalog versions differ")
            if home_id not in indexed:
                raise ValueError("Residential access is missing a published community")
            point = Point(lat=row["lat"], lng=row["lng"])
            entries = {}
            for link in indexed[home_id]:
                index, minutes = station_indices[link["station_id"]], link["walk_minutes"]
                if index in entries or not 0 <= minutes <= self.max_minutes:
                    raise ValueError("Invalid or duplicate residential station access")
                entries[index] = minutes
            if point in self.by_point and self.by_point[point] != entries:
                raise ValueError("Conflicting residential access at the same WGS-84 point")
            self.by_point[point] = entries

    def walks(self, point, limit):
        values = self.by_point.get(point)
        if limit > self.max_minutes or values is None:
            return None
        result = np.full(self.size, np.inf)
        for index, minutes in values.items():
            result[index] = minutes
        return result


class _UnknownFares:
    def lookup_fare(self, board_station_id: str, alight_station_id: str, fare_scope_id: str) -> FareQuote:
        return FareQuote()


class _UnverifiedWalks:
    def check_direct_walk(self, home: Point, work: Point) -> DirectWalkResult:
        return DirectWalkResult("unverified")


class MetroProvider:
    def __init__(
        self, network: MetroNetwork, config: CityConfig, *,
        fare_provider: FareProvider | None = None,
        walk_verifier: DirectWalkVerifier | None = None,
        access_index: ResidentialAccessIndex | None = None,
    ):
        if network.city != config.city_id:
            raise ValueError("Metro matrix and configuration must describe the same city")
        self.network = network
        self.station_ids = tuple(station.station_id for station in network.stations)
        self.station_points = network.points
        self.operating = np.array([station.operating for station in network.stations], dtype=bool)
        self.walk_factor = config.access.detour_factor * 60 / config.access.walk_speed_kmh
        self.direct_hint_factor = 60 / config.access.walk_speed_kmh
        self.initial_wait = config.metro_build.initial_wait_minutes
        self.warning_threshold = config.access.coverage_walk_minutes
        # Legacy station matrices do not establish an official billing scope.
        self.fare_scope = network.fare_scope_id or "unresolved"
        self.fares = fare_provider if fare_provider is not None else _UnknownFares()
        self.walks = walk_verifier if walk_verifier is not None else _UnverifiedWalks()
        if access_index and access_index.model_parameters is not None and access_index.model_parameters != {
            "walk_speed_kmh": config.access.walk_speed_kmh, "detour_factor": config.access.detour_factor,
        }:
            raise ValueError("Residential access and runtime walk models differ")
        self.access = access_index

    def _work_walks(self, work: Point, limit: float):
        return distances_km(work, self.station_points) * self.walk_factor

    def evaluate_many(
        self, homes: Sequence[Point], work: Point, *,
        max_home_walk_minutes: float, max_commute_minutes: float, safe_pruning: bool = True,
    ) -> list[RouteResult]:
        work_walk = self._work_walks(work, max_commute_minutes)
        work_indices = np.flatnonzero(self.operating & (work_walk <= max_commute_minutes if safe_pruning else True))
        warnings = (
            ("WORKPLACE_WALK_OVER_15_MINUTES",)
            if self.operating.any() and float(work_walk[self.operating].min()) > self.warning_threshold else ()
        )
        direct_limit = min(max_home_walk_minutes, max_commute_minutes)
        fare_cache: dict[tuple[str, str, str], FareQuote] = {}
        results = []
        # Bound temporary memory while visiting every home in the caller's cohort.
        for start in range(0, len(homes), 256):
            batch = homes[start:start + 256]
            if self.access:
                home_walks = [self.access.walks(home, max_home_walk_minutes) for home in batch]
                missing = [index for index, walk in enumerate(home_walks) if walk is None]
                estimated = distance_matrix_km([batch[index] for index in missing], self.station_points) * self.walk_factor
                for index, walk in zip(missing, estimated, strict=True):
                    home_walks[index] = walk
            else:
                home_walks = distance_matrix_km(batch, self.station_points) * self.walk_factor
            direct_distances = distances_km(work, batch)
            for home, home_walk, direct_distance in zip(batch, home_walks, direct_distances, strict=True):
                try:
                    options = self._fastest_metro(
                        home_walk, work_walk, work_indices, max_home_walk_minutes, max_commute_minutes, fare_cache,
                    )
                    walk = self.walks.check_direct_walk(home, work)
                    if walk.status == "verified" and walk.minutes <= direct_limit:
                        direct = RouteOption(
                            "direct_walk", "direct_walk", walk.minutes, walk.minutes, 0,
                            FareQuote(0, "verified", walk.evidence_id), "verified", evidence_id=walk.evidence_id,
                            segments=(RouteSegment("direct_walk", walk.minutes, evidence_id=walk.evidence_id),),
                        )
                        if not options or direct.minutes <= options[0].minutes:
                            options = [direct] if not options or direct.minutes < options[0].minutes else [*options, direct]
                    unverified = walk.status == "unverified" and direct_distance * self.direct_hint_factor <= direct_limit
                    selected = _choose(options) if options else None
                    results.append(RouteResult("ok" if selected else "unreachable", selected, bool(unverified), warnings))
                except RoutingUnavailable:
                    results.append(RouteResult("failed", warnings=warnings))
        return results

    def _fastest_metro(
        self, home_walk, work_walk, work_indices, max_home_walk, max_commute, fare_cache,
    ) -> list[RouteOption]:
        home_indices = np.flatnonzero(self.operating & (home_walk <= max_home_walk))
        if not len(home_indices) or not len(work_indices):
            return []
        rail = self.network.minutes[np.ix_(home_indices, work_indices)]
        totals = home_walk[home_indices, None] + self.initial_wait + rail + work_walk[None, work_indices]
        # A zero rail entry is a state identity, not evidence of boarding a train.
        totals[(rail <= 0) | (home_indices[:, None] == work_indices[None, :])] = np.inf
        best = float(totals.min())
        if not isfinite(best) or best > max_commute:
            return []

        options = []
        for row, column in np.argwhere(totals == best):
            board, alight = home_indices[row], work_indices[column]
            ids = self.station_ids[board], self.station_ids[alight]
            graph = self.network.graph
            paths = graph.paths(*ids, rail[row, column]) if graph else [(self.fare_scope, ())]
            if not paths:
                raise RoutingUnavailable("A shortest metro path has no reconstructable predecessors")
            for scope, path in paths:
                key = (*ids, scope)
                if key not in fare_cache:
                    fare_cache[key] = self.fares.lookup_fare(*key)
                identity = [edge.edge_id for edge in path] if graph else ids
                route_id = "metro:" + json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
                home_minutes, work_minutes = float(home_walk[board]), float(work_walk[alight])
                segments = [
                    RouteSegment("home_walk", home_minutes, to_station_id=ids[0]),
                    RouteSegment("initial_wait", self.initial_wait, ids[0], ids[0]),
                ]
                if graph:
                    for edge in path:
                        source = graph.states[edge.from_state_id]
                        destination = graph.states[edge.to_state_id]
                        ride = edge.kind == "ride"
                        segments.append(RouteSegment(
                            edge.kind, edge.minutes, source.station_id, destination.station_id,
                            line_id=source.line_id if ride else None,
                            direction_id=source.direction_id if ride else None,
                            service_pattern_id=source.service_pattern_id if ride else None,
                            evidence_id=edge.evidence_id,
                            walk_minutes=None if ride else edge.walk_minutes,
                            wait_minutes=None if ride else edge.wait_minutes,
                        ))
                else:
                    segments.append(RouteSegment("ride", float(rail[row, column]), *ids))
                segments.append(RouteSegment("work_walk", work_minutes, from_station_id=ids[1]))
                options.append(RouteOption(
                    route_id, "metro", best, home_minutes, work_minutes, fare_cache[key], "static_estimate",
                    board_station_id=ids[0], alight_station_id=ids[1], segments=tuple(segments),
                ))
        return options


def _choose(options: Sequence[RouteOption]) -> RouteOption:
    all_known = all(option.fare.fare_fen is not None for option in options)
    if all_known:
        return min(options, key=lambda option: (option.fare.fare_fen, option.route_id))
    selected = min(options, key=lambda option: option.route_id)
    return replace(selected, fare_order_verified=len(options) == 1)
