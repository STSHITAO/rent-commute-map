"""Local routing, fare and walking verification contracts."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite
from typing import Literal, Protocol

from ..services.geo import Point


class RoutingProvider(ABC):
    @abstractmethod
    def get_commute_minutes(self, origin: Point, mode: str, target_ids: list[str]) -> dict[str, float]:
        """Return known one-way road-mode times for the named WGS-84 origin."""


class RoutingUnavailable(RuntimeError):
    """A required local routing input could not be evaluated."""


FareStatus = Literal["official_rule", "verified", "unknown"]
WalkStatus = Literal["verified", "unverified", "unreachable"]


@dataclass(frozen=True, slots=True)
class FareQuote:
    fare_fen: int | None = None
    status: FareStatus = "unknown"
    evidence_id: str | None = None

    def __post_init__(self):
        invalid_status = self.status not in ("official_rule", "verified", "unknown")
        invalid_amount = self.fare_fen is not None and (type(self.fare_fen) is not int or self.fare_fen < 0)
        if invalid_status or invalid_amount or ((self.fare_fen is None) != (self.status == "unknown")):
            raise ValueError("Unknown fares must be null and known fares must be nonnegative integer fen")


def fare_fen_to_yuan(fare_fen: int | None) -> float | None:
    return None if fare_fen is None else fare_fen / 100


class FareProvider(Protocol):
    def lookup_fare(self, board_station_id: str, alight_station_id: str, fare_scope_id: str) -> FareQuote:
        """Return a directional station-pair fare in fen, or unknown."""


@dataclass(frozen=True, slots=True)
class DirectWalkResult:
    status: WalkStatus
    minutes: float | None = None
    evidence_id: str | None = None

    def __post_init__(self):
        if self.status == "verified":
            if self.minutes is None or not isfinite(self.minutes) or self.minutes < 0 or not self.evidence_id:
                raise ValueError("Verified walks require a finite duration and evidence")
        elif self.status not in ("unverified", "unreachable") or self.minutes is not None:
            raise ValueError("Unverified or unreachable walks cannot have a validated duration")


class DirectWalkVerifier(Protocol):
    def check_direct_walk(self, home: Point, work: Point) -> DirectWalkResult:
        """Check the actual pedestrian route or report that it could not be verified."""


@dataclass(frozen=True, slots=True)
class RouteSegment:
    kind: Literal["home_walk", "initial_wait", "ride", "transfer", "work_walk", "direct_walk"]
    minutes: float
    from_station_id: str | None = None
    to_station_id: str | None = None
    line_id: str | None = None
    direction_id: str | None = None
    service_pattern_id: str | None = None
    evidence_id: str | None = None
    walk_minutes: float | None = None
    wait_minutes: float | None = None


@dataclass(frozen=True, slots=True)
class RouteOption:
    route_id: str
    mode: Literal["metro", "direct_walk"]
    minutes: float
    home_walk_minutes: float
    work_walk_minutes: float
    fare: FareQuote
    estimate_status: Literal["static_estimate", "verified"]
    fare_order_verified: bool = True
    board_station_id: str | None = None
    alight_station_id: str | None = None
    evidence_id: str | None = None
    segments: tuple[RouteSegment, ...] = ()


@dataclass(frozen=True, slots=True)
class RouteResult:
    status: Literal["ok", "unreachable", "failed"]
    route: RouteOption | None = None
    unverified_direct_walk: bool = False
    warnings: tuple[str, ...] = ()


class MetroPlanner(Protocol):
    def evaluate_many(
        self, homes: Sequence[Point], work: Point, *,
        max_home_walk_minutes: float, max_commute_minutes: float, safe_pruning: bool = True,
    ) -> Sequence[RouteResult]:
        """Return one result per home in input order using the supplied constraint bounds."""
