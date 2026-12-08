"""Local coordinate conversion and WGS-84 spherical distances."""

from math import atan2, cos, hypot, pi, radians, sin, sqrt
from typing import Literal

import numpy as np
from numpy.typing import ArrayLike

EARTH_RADIUS_KM = 6371.0088
GCJ_AXIS = 6378245.0
GCJ_ECCENTRICITY_SQUARED = 0.00669342162296594323


def distance_km(origin: ArrayLike, destinations: ArrayLike):
    """Broadcast spherical distance over (longitude, latitude) degree pairs."""
    lon1, lat1 = np.moveaxis(np.radians(origin), -1, 0)
    lon2, lat2 = np.moveaxis(np.radians(destinations), -1, 0)
    haversine = (
        np.sin((lat2 - lat1) / 2) ** 2
        + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(haversine, 0, 1)))


def wgs84_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    """Apply the coordinate transform from refs/coordTransform_py at the API boundary."""
    if not (73.66 < lng < 135.05 and 3.86 < lat < 53.55):
        return lng, lat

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
    return lng + dlng, lat + dlat


def gcj02_to_wgs84(lng: float, lat: float) -> tuple[float, float]:
    """Invert the local coordinate transform to sub-meter precision."""
    estimate_lng, estimate_lat = lng, lat
    for _ in range(8):
        transformed_lng, transformed_lat = wgs84_to_gcj02(estimate_lng, estimate_lat)
        error_lng, error_lat = transformed_lng - lng, transformed_lat - lat
        if max(abs(error_lng), abs(error_lat)) < 1e-8:
            break
        estimate_lng -= error_lng
        estimate_lat -= error_lat
    return estimate_lng, estimate_lat


CoordType = Literal["wgs84", "gcj02", "bd09"]
BD_SCALE = pi * 3000 / 180


def gcj02_to_bd09(lng: float, lat: float) -> tuple[float, float]:
    """Convert GCJ-02 to BD-09 using the local reference equations."""
    radius = hypot(lng, lat) + 0.00002 * sin(lat * BD_SCALE)
    angle = atan2(lat, lng) + 0.000003 * cos(lng * BD_SCALE)
    return radius * cos(angle) + 0.0065, radius * sin(angle) + 0.006


def bd09_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    x, y = lng - 0.0065, lat - 0.006
    radius = hypot(x, y) - 0.00002 * sin(y * BD_SCALE)
    angle = atan2(y, x) - 0.000003 * cos(x * BD_SCALE)
    return radius * cos(angle), radius * sin(angle)


def bd09_to_wgs84(lng: float, lat: float) -> tuple[float, float]:
    return gcj02_to_wgs84(*bd09_to_gcj02(lng, lat))


def wgs84_to_bd09(lng: float, lat: float) -> tuple[float, float]:
    return gcj02_to_bd09(*wgs84_to_gcj02(lng, lat))


def to_wgs84(lng: float, lat: float, coord_type: CoordType) -> tuple[float, float]:
    if coord_type == "gcj02":
        return gcj02_to_wgs84(lng, lat)
    if coord_type == "bd09":
        return bd09_to_wgs84(lng, lat)
    return lng, lat
