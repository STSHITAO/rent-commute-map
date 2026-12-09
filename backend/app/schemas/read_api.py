"""Pydantic contracts for local place search and versioned route details."""

from typing import Annotated, Literal

from pydantic import Field

from ..config.city_config import CityId
from ..engine.interfaces import FareStatus, RouteSegment
from ..services.geo import DisplayPoint
from .optimize import ContractModel, Name, Workplace


class PublishedPlace(ContractModel):
    place_id: Name
    name: Name
    aliases: list[str]
    district: str | None
    type: Name
    point: DisplayPoint


class PlaceSearchResponse(ContractModel):
    release_id: str | None
    places_version: str | None
    items: list[PublishedPlace]


class MetroRouteRequest(ContractModel):
    release_id: Name | None = None
    city: CityId
    community_id: Name
    workplace: Workplace
    max_home_walk_minutes: Annotated[float, Field(ge=10, le=25)] = 15
    route_id: Name | None = None


class RouteVersions(ContractModel):
    release_id: str
    metro_version: str | None
    fare_version: str | None
    access_version: str | None
    algorithm_version: str


class MetroRouteResponse(ContractModel):
    release_id: str
    route_id: str | None
    status: Literal["ok", "unreachable", "unverified"]
    estimate_status: Literal["static_estimate", "verified", "unverified"] | None
    segments: list[RouteSegment]
    one_way_minutes: float | None
    one_way_fare: float | None
    fare_status: FareStatus
    fare_order_verified: bool | None
    fare_evidence_id: str | None
    unverified_direct_walk: bool
    warnings: list[str]
    route_strategy: Literal["fastest_valid"] = "fastest_valid"
    versions: RouteVersions
