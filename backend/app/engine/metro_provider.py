"""Door-to-door routing using precomputed WGS-84 metro station matrices."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from ..services.geo import distance_km
from .interfaces import RoutingProvider


ACCESS_STATION_COUNT = 3
WALK_MINUTES_PER_KM = 1.3 * 60 / 4.5
ENTRY_WAIT_MINUTES = 3.0


@dataclass(frozen=True)
class MetroNetwork:
    city: str
    names: tuple[str, ...]
    coordinates: NDArray[np.float64]
    minutes: NDArray[np.float64]
    stats: dict

    @classmethod
    def load(cls, path: Path) -> "MetroNetwork":
        with path.open(encoding="utf-8") as source:
            data = json.load(source)
        if data["coord_type"] != "wgs84":
            raise ValueError(f"Expected a WGS-84 metro matrix in {path}")
        stations = data["stations"]
        coordinates = np.array([(station["longitude"], station["latitude"]) for station in stations])
        minutes = np.array(data["minutes"], dtype=float)
        if (
            coordinates.shape != (len(stations), 2)
            or not len(stations)
            or not np.isfinite(coordinates).all()
            or (np.abs(coordinates) > [180, 90]).any()
            or minutes.shape != (len(stations), len(stations))
            or (minutes < 0).any()
            or not (minutes.diagonal() == 0).all()
            or np.isinf(minutes).any()
        ):
            raise ValueError(f"Invalid metro station coordinates or matrix in {path}")
        minutes[np.isnan(minutes)] = np.inf  # JSON null denotes disconnected stations.
        coordinates.flags.writeable = False
        minutes.flags.writeable = False
        return cls(
            data["city"],
            tuple(station["name"] for station in stations),
            coordinates,
            minutes,
            data["stats"],
        )

    def nearest_stations(self, point: tuple[float, float]):
        distances = distance_km(point, self.coordinates)
        nearest = np.argsort(distances, kind="stable")[:ACCESS_STATION_COUNT]
        return nearest, distances[nearest] * WALK_MINUTES_PER_KM


class MetroRoutingProvider(RoutingProvider):
    def __init__(self, network: MetroNetwork, targets: Mapping[str, tuple[float, float]]):
        self.network = network
        self.target_access = {
            target: network.nearest_stations(point) for target, point in targets.items()
        }

    def get_commute_minutes(
        self, origin: tuple[float, float], mode: str, target_ids: list[str]
    ) -> dict[str, float]:
        if mode != "metro":
            raise ValueError("MetroRoutingProvider requires metro mode.")
        source_indices, source_walk = self.network.nearest_stations(origin)
        results = {}
        for target_id in target_ids:
            if target_id not in self.target_access:
                continue
            target_indices, target_walk = self.target_access[target_id]
            rail = self.network.minutes[np.ix_(source_indices, target_indices)]
            minutes = (source_walk[:, None] + rail + target_walk).min() + ENTRY_WAIT_MINUTES
            if isfinite(minutes):
                results[target_id] = float(minutes)
        return results
