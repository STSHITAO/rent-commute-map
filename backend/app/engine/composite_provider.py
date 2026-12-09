"""Dispatch each commute mode to the corresponding local provider."""

from ..services.geo import Point
from .interfaces import RoutingProvider


class MetroUnavailableError(RuntimeError):
    """A metro query requires a city matrix that has not been loaded."""


class CompositeRoutingProvider(RoutingProvider):
    def __init__(self, metro: RoutingProvider | None, valhalla: RoutingProvider):
        self.metro = metro
        self.valhalla = valhalla

    def get_commute_minutes(
        self, origin: Point, mode: str, target_ids: list[str]
    ) -> dict[str, float]:
        if mode == "metro":
            if self.metro is None:
                raise MetroUnavailableError("Metro matrix unavailable for the requested city.")
            return self.metro.get_commute_minutes(origin, mode, target_ids)
        return self.valhalla.get_commute_minutes(origin, mode, target_ids)
