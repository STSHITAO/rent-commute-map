"""Valhalla adapter for the local WGS-84 road network."""

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

import httpx

from .interfaces import RoutingProvider


VALHALLA_URL = "http://localhost:8002"
COSTING = {"driving": "auto", "cycling": "bicycle", "walking": "pedestrian"}


class ValhallaResponseError(RuntimeError):
    """Valhalla returned a response outside its API contract."""


def valhalla_is_reachable(client: httpx.Client) -> bool:
    try:
        return client.get("/status", timeout=2).is_success
    except httpx.RequestError:
        return False


def _location(point: tuple[float, float]) -> dict[str, float]:
    return {"lon": point[0], "lat": point[1]}


class ValhallaRoutingProvider(RoutingProvider):
    def __init__(
        self,
        targets: Mapping[str, tuple[float, float]],
        client: httpx.Client,
        *,
        driving_peak_factor: float = 1.75,
        batch_size: int = 50,
    ):
        if not 1 <= batch_size <= 50:
            raise ValueError("Valhalla target batches must contain 1 to 50 entries.")
        if not isfinite(driving_peak_factor) or driving_peak_factor <= 0:
            raise ValueError("The driving peak factor must be finite and positive.")
        self.targets = targets
        self.client = client
        self.driving_peak_factor = driving_peak_factor
        self.batch_size = batch_size

    def get_commute_minutes(
        self, origin: tuple[float, float], mode: str, target_ids: list[str]
    ) -> dict[str, float]:
        costing = COSTING[mode]
        known_ids = list(dict.fromkeys(target for target in target_ids if target in self.targets))
        results: dict[str, float] = {}
        for offset in range(0, len(known_ids), self.batch_size):
            batch = known_ids[offset : offset + self.batch_size]
            results.update(self._matrix_batch(origin, costing, batch))
        return results

    def _matrix_batch(
        self, origin: tuple[float, float], costing: str, batch: list[str]
    ) -> dict[str, float]:
        response = self.client.post(
            "/sources_to_targets",
            json={
                "sources": [_location(origin)],
                "targets": [_location(self.targets[target]) for target in batch],
                "costing": costing,
                "units": "kilometers",
                "verbose": True,
            },
        )
        if response.is_client_error:
            try:
                error_code = response.json().get("error_code")
            except (ValueError, AttributeError):
                error_code = None
            if error_code in {170, 171, 442}:
                # A correlation error can fail the whole matrix. Isolate the bad point.
                if len(batch) == 1:
                    return {}
                split = len(batch) // 2
                return self._matrix_batch(origin, costing, batch[:split]) | self._matrix_batch(
                    origin, costing, batch[split:]
                )

        response.raise_for_status()
        factor = self.driving_peak_factor if costing == "auto" else 1.0
        try:
            rows = response.json()["sources_to_targets"]
            row, = rows
            if len(row) != len(batch):
                raise ValueError("Wrong target count")
            results = {}
            for position, cell in enumerate(row):
                if cell is None:
                    continue
                target_index = cell.get("to_index", position)
                if type(target_index) is not int or not 0 <= target_index < len(batch):
                    raise ValueError("Invalid target index")
                seconds = cell.get("time")
                if seconds is None:
                    continue
                if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
                    raise ValueError("Invalid travel time")
                results[batch[target_index]] = seconds * factor / 60
            return results
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ValhallaResponseError("Invalid Valhalla time matrix.") from error

    def get_isochrone(
        self,
        center: tuple[float, float],
        mode: str,
        contour_minutes: Sequence[int],
        *,
        reverse: bool = True,
    ) -> dict[str, Any]:
        """Return Valhalla's WGS-84 GeoJSON contours, directed toward center by default."""
        if not contour_minutes or any(
            type(value) is not int or value <= 0 for value in contour_minutes
        ):
            raise ValueError("Isochrone contours require positive whole minutes.")

        response = self.client.post(
            "/isochrone",
            json={
                "locations": [_location(center)],
                "costing": COSTING[mode],
                "contours": [{"time": minutes} for minutes in sorted(set(contour_minutes))],
                "polygons": True,
                "reverse": reverse,
            },
        )
        response.raise_for_status()
        try:
            result = response.json()
            if result["type"] != "FeatureCollection" or not isinstance(result["features"], list):
                raise ValueError("Expected a GeoJSON FeatureCollection")
        except (KeyError, TypeError, ValueError) as error:
            raise ValhallaResponseError("Invalid Valhalla isochrone.") from error
        return result
