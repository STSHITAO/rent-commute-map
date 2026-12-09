"""Named coordinates, local datum conversion and vectorized spherical distance."""

from dataclasses import dataclass
from math import atan2, cos, hypot, isfinite, pi, radians, sin, sqrt
from numbers import Real
from typing import Literal, Sequence

import numpy as np
from numpy.typing import NDArray


CoordType = Literal["wgs84", "gcj02", "bd09"]
EARTH_RADIUS_KM = 6371.0088
GCJ_AXIS = 6378245.0
GCJ_ECCENTRICITY_SQUARED = 0.00669342162296594323
BD_SCALE = pi * 3000 / 180


@dataclass(frozen=True, slots=True, kw_only=True)
class Coordinates:
    lat: float
    lng: float

    def __post_init__(self):
        for field, limit in (("lat", 90), ("lng", 180)):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value) or abs(value) > limit:
                raise ValueError(f"Invalid {field}")
            object.__setattr__(self, field, float(value))


@dataclass(frozen=True, slots=True, kw_only=True)
class Point(Coordinates):
    """Validated WGS-84 point used by the calculation and storage layers."""


@dataclass(frozen=True, slots=True, kw_only=True)
class DisplayPoint(Point):
    gcj02_lat: float
    gcj02_lng: float


def _distances(origins: Sequence[Point], destinations: Sequence[Point]) -> NDArray[np.float64]:
    lat1 = np.radians([point.lat for point in origins])[:, None]
    lng1 = np.radians([point.lng for point in origins])[:, None]
    lat2 = np.radians([point.lat for point in destinations])[None, :]
    lng2 = np.radians([point.lng for point in destinations])[None, :]
    haversine = np.sin((lat2 - lat1) / 2) ** 2
    haversine += np.cos(lat1) * np.cos(lat2) * np.sin((lng2 - lng1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(haversine, 0, 1)))


def distance_matrix_km(origins: Sequence[Point], destinations: Sequence[Point]) -> NDArray[np.float64]:
    return _distances(origins, destinations)


def distances_km(origin: Point, destinations: Sequence[Point]) -> NDArray[np.float64]:
    return _distances([origin], destinations)[0]


def distance_km(origin: Point, destination: Point) -> float:
    return float(_distances([origin], [destination])[0, 0])


def _gcj_coordinates(point: Point) -> Coordinates:
    lng, lat = point.lng, point.lat
    if not (73.66 < lng < 135.05 and 3.86 < lat < 53.55):
        return Coordinates(lat=lat, lng=lng)

    x, y = lng - 105.0, lat - 35.0
    common = 2 / 3 * (20 * sin(6 * x * pi) + 20 * sin(2 * x * pi))
    dlat = -100 + 2 * x + 3 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * sqrt(abs(x))
    dlat += common + 2 / 3 * (
        20 * sin(y * pi) + 40 * sin(y * pi / 3)
        + 160 * sin(y * pi / 12) + 320 * sin(y * pi / 30)
    )
    dlng = 300 + x + 2 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * sqrt(abs(x))
    dlng += common + 2 / 3 * (
        20 * sin(x * pi) + 40 * sin(x * pi / 3)
        + 150 * sin(x * pi / 12) + 300 * sin(x * pi / 30)
    )
    rad_lat = radians(lat)
    magic = 1 - GCJ_ECCENTRICITY_SQUARED * sin(rad_lat) ** 2
    dlat *= 180 * magic ** 1.5 / (pi * GCJ_AXIS * (1 - GCJ_ECCENTRICITY_SQUARED))
    dlng *= 180 * sqrt(magic) / (pi * GCJ_AXIS * cos(rad_lat))
    return Coordinates(lat=lat + dlat, lng=lng + dlng)


def wgs84_to_gcj02(point: Point) -> DisplayPoint:
    display = _gcj_coordinates(point)
    return DisplayPoint(lat=point.lat, lng=point.lng, gcj02_lat=display.lat, gcj02_lng=display.lng)


def gcj02_to_wgs84(source: Coordinates) -> Point:
    estimate = Point(lat=source.lat, lng=source.lng)
    for _ in range(8):
        transformed = _gcj_coordinates(estimate)
        lat_error = transformed.lat - source.lat
        lng_error = transformed.lng - source.lng
        if max(abs(lat_error), abs(lng_error)) < 1e-8:
            break
        estimate = Point(lat=estimate.lat - lat_error, lng=estimate.lng - lng_error)
    return estimate


def gcj02_to_bd09(source: Coordinates) -> Coordinates:
    radius = hypot(source.lng, source.lat) + 0.00002 * sin(source.lat * BD_SCALE)
    angle = atan2(source.lat, source.lng) + 0.000003 * cos(source.lng * BD_SCALE)
    return Coordinates(lat=radius * sin(angle) + 0.006, lng=radius * cos(angle) + 0.0065)


def bd09_to_gcj02(source: Coordinates) -> Coordinates:
    x, y = source.lng - 0.0065, source.lat - 0.006
    radius = hypot(x, y) - 0.00002 * sin(y * BD_SCALE)
    angle = atan2(y, x) - 0.000003 * cos(x * BD_SCALE)
    return Coordinates(lat=radius * sin(angle), lng=radius * cos(angle))


def bd09_to_wgs84(source: Coordinates) -> Point:
    return gcj02_to_wgs84(bd09_to_gcj02(source))


def wgs84_to_bd09(point: Point) -> Coordinates:
    return gcj02_to_bd09(_gcj_coordinates(point))


def to_wgs84(source: Coordinates, coord_type: CoordType) -> Point:
    if coord_type == "gcj02":
        return gcj02_to_wgs84(source)
    if coord_type == "bd09":
        return bd09_to_wgs84(source)
    if coord_type != "wgs84":
        raise ValueError("Unknown coordinate reference system")
    return Point(lat=source.lat, lng=source.lng)
