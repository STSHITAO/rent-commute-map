"""Routing contract shared by the optimizer and future local providers."""

from abc import ABC, abstractmethod


class RoutingProvider(ABC):
    @abstractmethod
    def get_commute_minutes(
        self, origin: tuple[float, float], mode: str, target_ids: list[str]
    ) -> dict[str, float]:
        """Return one-way travel minutes from a WGS-84 (longitude, latitude) origin.

        Targets use zero-based workplace indices from the request, encoded as
        strings. Bind those IDs to workplace coordinates when preparing the
        provider for a request. Omit unreachable targets from the result.
        """
        raise NotImplementedError
