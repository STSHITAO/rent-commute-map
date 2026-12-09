"""Validated city settings and fare rules, loaded from local YAML files."""

import hashlib
import json
from collections.abc import Iterator, Mapping
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from ..services.geo import Point


DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[3] / "config" / "cities"
CityId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$")]
Layout = Literal["1br", "2br", "3br"]
Nonnegative = Annotated[float, Field(ge=0)]
Positive = Annotated[float, Field(gt=0)]
PositiveInt = Annotated[int, Field(gt=0)]
Name = Annotated[str, Field(min_length=1)]
Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)


class BoundingBox(ConfigModel):
    kind: Literal["bbox"]
    status: Literal["draft", "verified"]
    west_lng: Longitude
    south_lat: Latitude
    east_lng: Longitude
    north_lat: Latitude

    @model_validator(mode="after")
    def check_extent(self):
        if self.west_lng >= self.east_lng or self.south_lat >= self.north_lat:
            raise ValueError("Expected ordered southwest and northeast limits")
        return self

    def contains_point(self, point: Point) -> bool:
        return self.west_lng <= point.lng <= self.east_lng and self.south_lat <= point.lat <= self.north_lat


def _ring_position(ring: tuple[Point, ...], point: Point) -> int:
    """Return 0 outside, 1 inside, or 2 on a GeoJSON ring boundary."""
    inside = False
    for a, b in zip(ring, ring[1:]):
        dx, dy = b.lng - a.lng, b.lat - a.lat
        if (
            min(a.lng, b.lng) <= point.lng <= max(a.lng, b.lng)
            and min(a.lat, b.lat) <= point.lat <= max(a.lat, b.lat)
            and abs((point.lng - a.lng) * dy - (point.lat - a.lat) * dx) <= 1e-12
        ):
            return 2
        if (a.lat > point.lat) != (b.lat > point.lat):
            inside ^= point.lng < a.lng + (point.lat - a.lat) * dx / dy
    return int(inside)


class PolygonArea(ConfigModel):
    kind: Literal["geojson"]
    status: Literal["draft", "verified"]
    path: Name
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    _polygons: tuple[tuple[tuple[Point, ...], ...], ...] = PrivateAttr(default=())

    def load_geometry(self, base: Path) -> None:
        path = (base / self.path).resolve()
        if Path(self.path).is_absolute() or not path.is_relative_to(base.resolve()):
            raise ValueError("Service geometry must be under the configuration directory")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ValueError("Service geometry checksum mismatch")
        geometry = json.loads(raw)
        if geometry.get("type") == "Feature":
            geometry = geometry["geometry"]
        if geometry.get("type") == "Polygon":
            source = [geometry["coordinates"]]
        elif geometry.get("type") == "MultiPolygon":
            source = geometry["coordinates"]
        else:
            raise ValueError("Expected a GeoJSON Polygon or MultiPolygon")
        if geometry.get("crs") is not None:
            raise ValueError("Service GeoJSON must use WGS-84")
        polygons = []
        for polygon in source:
            rings = []
            for ring in polygon:
                points = tuple(Point(lat=lat, lng=lng) for lng, lat in ring)
                if len(points) < 4 or points[0] != points[-1] or len(set(points)) < 3:
                    raise ValueError("Expected a closed GeoJSON ring")
                rings.append(points)
            if not rings:
                raise ValueError("Expected a non-empty service polygon")
            polygons.append(tuple(rings))
        if not polygons:
            raise ValueError("Expected at least one service polygon")
        self._polygons = tuple(polygons)

    def public_geometry(self) -> dict:
        coordinates = [
            [[[point.lng, point.lat] for point in ring] for ring in polygon] for polygon in self._polygons
        ]
        return {"type": "MultiPolygon", "coordinates": coordinates}

    def contains_point(self, point: Point) -> bool:
        if not self._polygons:
            raise ValueError("Service geometry has not been loaded")
        for shell, *holes in self._polygons:
            location = _ring_position(shell, point)
            if location == 2 or (location == 1 and all(_ring_position(hole, point) != 1 for hole in holes)):
                return True
        return False


class MetroSpeeds(ConfigModel):
    urban: Positive
    outer: Positive


class MetroBuild(ConfigModel):
    extract_ids: Annotated[list[Name], Field(min_length=1)]
    network_ids: Annotated[list[Name], Field(min_length=1)]
    transfer_evidence: Name
    station_merge_max_m: Positive
    transfer_max_m: Positive
    speeds_kmh: MetroSpeeds
    outer_min_km: Positive
    dwell_minutes: Nonnegative
    initial_wait_minutes: Nonnegative


class AccessConfig(ConfigModel):
    walk_speed_kmh: Positive
    detour_factor: Annotated[float, Field(ge=1)]
    home_index_max_minutes: Literal[25]
    coverage_walk_minutes: Literal[15]
    verified_walk_artifact: Name | None


class BaselineConfig(ConfigModel):
    min_qualified_communities: PositiveInt


class FareTail(ConfigModel):
    after_m: PositiveInt
    step_m: PositiveInt
    add_fen: PositiveInt


FareTier = Annotated[tuple[PositiveInt, PositiveInt], Field(strict=False)]


class FarePolicy(ConfigModel):
    policy_id: Name
    effective_from: str
    passenger: Literal["adult_full"]
    source_url: Annotated[str, Field(pattern=r"^https://[^\s]+$")]
    covered_scope_ids: Annotated[list[Name], Field(min_length=1)]
    excluded_scope_ids: list[Name]
    tiers: Annotated[list[FareTier], Field(min_length=1)]
    tail: FareTail

    @model_validator(mode="after")
    def check_policy(self):
        if date.fromisoformat(self.effective_from).isoformat() != self.effective_from:
            raise ValueError("Expected YYYY-MM-DD fare effective date")
        if any(m1 >= m2 or f1 >= f2 for (m1, f1), (m2, f2) in zip(self.tiers, self.tiers[1:])):
            raise ValueError("Fare tiers must increase in distance and price")
        if self.tail.after_m != self.tiers[-1][0]:
            raise ValueError("Fare tail must start at the last tier boundary")
        if set(self.covered_scope_ids) & set(self.excluded_scope_ids):
            raise ValueError("Fare scope cannot be both covered and excluded")
        return self


def calculate_stepped_fare_fen(billed_distance_m: int, fare_policy: FarePolicy) -> int:
    if type(billed_distance_m) is not int or billed_distance_m < 0:
        raise ValueError("Billing distance must be a nonnegative integer number of meters")
    for upper_m, fen in fare_policy.tiers:
        if billed_distance_m <= upper_m:
            return fen
    tail = fare_policy.tail
    steps = (billed_distance_m - tail.after_m + tail.step_m - 1) // tail.step_m
    return fare_policy.tiers[-1][1] + steps * tail.add_fen


class RentCollection(ConfigModel):
    required_districts: list[Name] = Field(default_factory=list)
    listing_host: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,}$")] | None = None
    catalog_match_max_m: Positive = 200
    min_city_independent_samples: Annotated[int, Field(ge=3000)] = 3000
    min_qualified_communities: Annotated[int, Field(ge=200)] = 200
    min_station_coverage: Annotated[float, Field(ge=.70, le=1)] = .70
    min_coordinate_match_rate: Annotated[float, Field(ge=.90, le=1)] = .90
    min_holdout_count: Annotated[int, Field(ge=100)] = 100
    max_rent_mdape: Annotated[float, Field(gt=0, le=.20)] = .20

    @model_validator(mode="after")
    def check_districts(self):
        if any(not district.strip() or district != district.strip() for district in self.required_districts):
            raise ValueError("Expected canonical district names")
        if len(set(self.required_districts)) != len(self.required_districts):
            raise ValueError("Duplicate required district")
        return self


class CityConfig(ConfigModel):
    city_id: CityId
    display_name: Name
    timezone: Name
    service_area: Annotated[BoundingBox | PolygonArea, Field(discriminator="kind")]
    validation_layouts: Annotated[list[Layout], Field(min_length=1)]
    open_layouts: list[Layout]
    metro_build: MetroBuild
    access: AccessConfig
    baseline: BaselineConfig
    fare: FarePolicy
    rent_collection: RentCollection = Field(default_factory=RentCollection)

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, timezone: str) -> str:
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError("Unknown IANA time zone") from error
        return timezone

    @model_validator(mode="after")
    def check_layouts(self):
        for layouts in (self.open_layouts, self.validation_layouts):
            if len(set(layouts)) != len(layouts):
                raise ValueError("Duplicate layout")
        if not set(self.open_layouts) <= set(self.validation_layouts):
            raise ValueError("Open layouts must be in validation_layouts")
        if self.open_layouts and self.service_area.status != "verified":
            raise ValueError("An unverified service area cannot open layouts")
        return self

    def contains_point(self, point: Point) -> bool:
        return self.service_area.contains_point(point)


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            value = self.construct_object(key, deep=deep)
            if value in seen:
                raise ValueError(f"Duplicate YAML key: {value}")
            seen.add(value)
        return super().construct_mapping(node, deep=deep)


class CityConfigRegistry(Mapping[str, CityConfig]):
    def __init__(self, cities: Mapping[str, CityConfig]):
        if any(city != config.city_id for city, config in cities.items()):
            raise ValueError("City registry key must match city_id")
        self._cities = MappingProxyType(dict(cities))

    def __getitem__(self, key: str) -> CityConfig:
        return self._cities[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._cities)

    def __len__(self) -> int:
        return len(self._cities)

    @classmethod
    def load(cls, directory: Path = DEFAULT_CONFIG_DIR) -> "CityConfigRegistry":
        configs = {}
        for path in sorted(directory.glob("*.yaml")):
            config = CityConfig.model_validate(yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueLoader))
            if path.stem != config.city_id or config.city_id in configs:
                raise ValueError(f"Invalid city ID for {path.name}")
            if isinstance(config.service_area, PolygonArea):
                config.service_area.load_geometry(directory)
            configs[config.city_id] = config
        if not configs:
            raise ValueError("No city YAML configurations found")
        return cls(configs)
