"""Read only from a single pinned release per request."""

import sqlite3
import unicodedata
from typing import Annotated

import h3
from fastapi import APIRouter, HTTPException, Query, Request

from .config.city_config import BoundingBox, CityId, Latitude, Layout, Longitude, PolygonArea
from .db.release_reader import ReleaseNotFound, ReleaseUnavailable, TrafficVersions
from .engine.interfaces import RoutingUnavailable, fare_fen_to_yuan
from .schemas.optimize import PriceType, RentalType
from .schemas.read_api import MetroRouteRequest, MetroRouteResponse, PlaceSearchResponse, RouteVersions
from .services.geo import Point, wgs84_to_gcj02


def _error(code, reason):
    return HTTPException(code, detail={"reason_code": reason})


def _pin(request, release_id):
    source = request.app.state.release_source
    try:
        snapshot = source.pin() if release_id is None else source.pin(release_id)
    except ReleaseNotFound as error:
        raise _error(404, "RELEASE_NOT_FOUND") from error
    except ReleaseUnavailable as error:
        raise _error(503, "RELEASE_UNAVAILABLE") from error
    if release_id is not None and (snapshot is None or release_id != snapshot.release_id):
        raise _error(404, "RELEASE_NOT_FOUND")
    return snapshot


def _config(request, city):
    config = request.app.state.configs.get(city)
    if config is None:
        raise _error(404, "UNKNOWN_CITY")
    return config


def _unit(snapshot, city, layout, rental_type, price_type):
    if snapshot:
        return next((unit for unit in snapshot.units if unit.accepted and (
            unit.city, unit.layout, unit.rental_type, unit.price_type
        ) == (city, layout, rental_type, price_type)), None)
    return None


def _version(snapshot, unit=None):
    return {"release_id": snapshot.release_id if snapshot else None,
            "rent_version": unit.rent_version if unit else None}


def _traffic(snapshot, city):
    versions = snapshot.traffic_versions(city) if snapshot else TrafficVersions()
    return {
        "metro_version": versions.metro, "fare_version": versions.fare,
        "access_version": versions.access, "places_version": versions.places,
    }


def _rent_status(unit, today):
    try:
        freshness = unit.freshness(today)
    except ReleaseUnavailable as error:
        raise _error(503, "RELEASE_UNAVAILABLE") from error
    return {
        "city": unit.city, "layout": unit.layout, "rental_type": unit.rental_type, "price_type": unit.price_type,
        "rent_version": unit.rent_version, "observed_from": unit.observed_from, "observed_to": unit.observed_to,
        "published_at": unit.published_at, "age_days": (today - unit.observed_to).days, "freshness": freshness,
        "approved_source_ids": sorted(unit.approved_source_ids), "accepted": unit.accepted,
        "coverage": unit.coverage, "coverage_metro_version": unit.coverage_metro_version,
        "quality": {
            "independent_sample_count": unit.independent_sample_count, "coordinate_match_rate": unit.coordinate_match_rate,
            "holdout_count": unit.holdout_count, "rent_mdape": unit.rent_mdape,
        },
    }


def _normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _place_rank(item, query):
    names = [_normalized(text) for text in (item["name"], *item["aliases"])]
    if query in names:
        return 0
    if any(text.startswith(query) for text in names):
        return 1
    if any(query in text for text in names):
        return 2
    return None


def _bbox(west, south, east, north):
    edges = (west, south, east, north)
    if all(value is None for value in edges):
        return None
    if None in edges or west >= east or south >= north:
        raise _error(422, "INVALID_WGS84_BBOX")
    return BoundingBox(kind="bbox", status="verified", west_lng=west, south_lat=south, east_lng=east, north_lat=north)


def _coverage(row, freshness):
    if row["coverage"] == "missing":
        return {**row, "rent_p25": None, "rent_median": None, "rent_p75": None}
    return {**row, "coverage": "stale"} if freshness == "stale" else row


def _boundary(row):
    return [Point(lat=lat, lng=lng) for lat, lng in h3.cell_to_boundary(row["h3_cell"])]


def _intersects(boundary, bbox):
    if bbox is None:
        return True
    # Separating axis test between the viewport and the H3 polygon in WGS-84 degrees.
    corners = [
        Point(lat=lat, lng=lng)
        for lat in (bbox.south_lat, bbox.north_lat) for lng in (bbox.west_lng, bbox.east_lng)
    ]
    axes = [(0, 1), (1, 0)] + [
        (b.lat - a.lat, a.lng - b.lng) for a, b in zip(boundary, [*boundary[1:], boundary[0]], strict=True)
    ]
    for x, y in axes:
        cell = [x * point.lng + y * point.lat for point in boundary]
        viewport = [x * point.lng + y * point.lat for point in corners]
        if max(cell) < min(viewport) or max(viewport) < min(cell):
            return False
    return True


def _grid_display(row, boundary):
    wgs84 = [[point.lng, point.lat] for point in boundary]
    display = [wgs84_to_gcj02(point) for point in boundary]
    return {
        **row, "geometry": {"type": "Polygon", "coordinates": [[*wgs84, wgs84[0]]]},
        "gcj02_boundary": [[point.gcj02_lat, point.gcj02_lng] for point in display],
    }


def read_router(clock, routing_for):
    router = APIRouter(prefix="/api/v1")

    @router.get("/cities")
    def cities(request: Request, release_id: str | None = None):
        snapshot = _pin(request, release_id)
        result = []
        if snapshot:
            for city, config in request.app.state.configs.items():
                if config.service_area.status != "verified":
                    continue
                today = clock(config)
                units = [
                    _rent_status(unit, today) for unit in snapshot.units
                    if unit.city == city and unit.accepted and unit.layout in config.open_layouts
                    and unit.coverage.qualified_communities and (unit.rental_type, unit.price_type) == ("entire", "listing")
                ]
                units = [unit for unit in units if unit["freshness"] != "stale"]
                if units and routing_for(request, config, snapshot) is not None:
                    area = config.service_area
                    public_area = area.model_dump(exclude={"path"})
                    if isinstance(area, PolygonArea):
                        public_area["geometry"] = area.public_geometry()
                    result.append({
                        "city": city, "display_name": config.display_name, "service_area": public_area,
                        "open_layouts": sorted({unit["layout"] for unit in units}), "modes": ["metro"],
                        "rent_units": units, **_traffic(snapshot, city),
                    })
        return {"release_id": snapshot.release_id if snapshot else None, "cities": result}

    @router.get("/places/search", response_model=PlaceSearchResponse)
    def places(
        request: Request, city: CityId, q: Annotated[str, Query(max_length=128)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10, release_id: str | None = None,
    ):
        _config(request, city)
        snapshot = _pin(request, release_id)
        query = _normalized(q)
        lookup = getattr(snapshot, "places", None)
        matches = []
        if query and lookup:
            for item in lookup(city):
                rank = _place_rank(item, query)
                if rank is not None:
                    matches.append((rank, _normalized(item["name"]), item["place_id"], item))
        matches.sort(key=lambda row: row[:3])
        return {
            "release_id": snapshot.release_id if snapshot else None, "places_version": _traffic(snapshot, city)["places_version"],
            "items": [{**row[3], "point": wgs84_to_gcj02(row[3]["point"])} for row in matches[:limit]],
        }

    @router.get("/cities/{city}/heatmap")
    def heatmap(
        request: Request, city: CityId, room_type: Layout = "2br",
        rental_type: RentalType = "entire", price_type: PriceType = "listing",
        west_lng: Longitude | None = None, south_lat: Latitude | None = None,
        east_lng: Longitude | None = None, north_lat: Latitude | None = None, release_id: str | None = None,
    ):
        config = _config(request, city)
        bbox = _bbox(west_lng, south_lat, east_lng, north_lat)
        snapshot = _pin(request, release_id)
        unit = _unit(snapshot, city, room_type, rental_type, price_type)
        freshness = _rent_status(unit, clock(config))["freshness"] if unit else None
        try:
            grids, stations = snapshot.heatmap(unit) if unit else ([], [])
        except (ReleaseUnavailable, sqlite3.Error) as error:
            raise _error(503, "RELEASE_UNAVAILABLE") from error
        grid_result = []
        for row in grids:
            boundary = _boundary(row)
            if _intersects(boundary, bbox):
                grid_result.append(_grid_display(_coverage(row, freshness), boundary))
        network = snapshot.metro_network(city) if snapshot else None
        locations = {station.station_id: station for station in network.stations} if network else {}
        station_result = []
        for row in stations:
            station = locations.get(row["station_id"])
            if bbox is not None and (station is None or not bbox.contains_point(station.point)):
                continue
            item = _coverage(row, freshness)
            if station:
                item = {**item, "point": wgs84_to_gcj02(station.point), "station_name": station.name}
            station_result.append(item)
        return {
            "city": city, "room_type": room_type, "rental_type": rental_type, "price_type": price_type,
            **_version(snapshot, unit), **_traffic(snapshot, city), "freshness": freshness,
            "coarse_heatmap": grid_result, "station_heatmap": station_result,
        }

    @router.get("/communities/{id}")
    def community(
        request: Request, id: str, city: CityId, layout: Layout,
        rental_type: RentalType = "entire", price_type: PriceType = "listing", release_id: str | None = None,
    ):
        config = _config(request, city)
        snapshot = _pin(request, release_id)
        unit = _unit(snapshot, city, layout, rental_type, price_type)
        try:
            item = snapshot.community_detail(unit, id) if unit else None
        except (ReleaseUnavailable, sqlite3.Error, ValueError) as error:
            raise _error(503, "RELEASE_UNAVAILABLE") from error
        if item is None:
            raise _error(404, "COMMUNITY_UNIT_NOT_FOUND")
        return {**item, **_version(snapshot, unit), "city": city, "layout": layout,
                "rental_type": rental_type, "price_type": price_type,
                "freshness": _rent_status(unit, clock(config))["freshness"], "point": wgs84_to_gcj02(item["point"])}

    @router.post("/routes/metro", response_model=MetroRouteResponse)
    def route(request: Request, body: MetroRouteRequest):
        config = _config(request, body.city)
        snapshot = _pin(request, body.release_id)
        try:
            home = snapshot.community_point(body.city, body.community_id) if snapshot else None
        except (ReleaseUnavailable, sqlite3.Error) as error:
            raise _error(503, "RELEASE_UNAVAILABLE") from error
        if home is None or not config.contains_point(home):
            raise _error(404, "COMMUNITY_NOT_FOUND")
        try:
            destination = body.workplace.as_wgs84()
        except ValueError as error:
            raise _error(422, "INVALID_COORDINATES") from error
        if not config.contains_point(destination):
            raise _error(422, "WORKPLACE_OUTSIDE_SERVICE_AREA")
        try:
            routing = routing_for(request, config, snapshot)
            if routing is None:
                raise RoutingUnavailable
            result, = routing.evaluate_many(
                [home], destination, max_home_walk_minutes=body.max_home_walk_minutes,
                max_commute_minutes=body.workplace.max_commute_minutes,
            )
            if result.status == "failed":
                raise RoutingUnavailable
        except RoutingUnavailable as error:
            raise _error(503, "METRO_UNAVAILABLE") from error
        selected = result.route
        if body.route_id is not None and (not selected or selected.route_id != body.route_id):
            raise _error(409, "ROUTE_ID_MISMATCH")
        versions = snapshot.traffic_versions(body.city)
        unverified = result.unverified_direct_walk
        return MetroRouteResponse(
            release_id=snapshot.release_id, route_id=selected.route_id if selected else None,
            status="ok" if selected else "unverified" if unverified else "unreachable",
            estimate_status=selected.estimate_status if selected else "unverified" if unverified else None,
            segments=list(selected.segments) if selected else [],
            one_way_minutes=selected.minutes if selected else None,
            one_way_fare=fare_fen_to_yuan(selected.fare.fare_fen) if selected else None,
            fare_status=selected.fare.status if selected else "unknown",
            fare_order_verified=selected.fare_order_verified if selected else None,
            fare_evidence_id=selected.fare.evidence_id if selected else None,
            unverified_direct_walk=unverified, warnings=list(result.warnings),
            versions=RouteVersions(
                release_id=snapshot.release_id, metro_version=versions.metro, fare_version=versions.fare,
                access_version=versions.access, algorithm_version=snapshot.algorithm_version,
            ),
        )

    @router.get("/data/status")
    def data_status(
        request: Request, city: CityId | None = None, layout: Layout | None = None,
        rental_type: RentalType | None = None, price_type: PriceType | None = None, release_id: str | None = None,
    ):
        configs = request.app.state.configs
        active_configs = [_config(request, city)] if city else list(configs.values())
        snapshot = _pin(request, release_id)
        units = []
        for config in active_configs:
            today = clock(config)
            for unit in snapshot.units if snapshot else ():
                if unit.city == config.city_id and all(
                    value is None or value == actual for value, actual in (
                        (layout, unit.layout), (rental_type, unit.rental_type), (price_type, unit.price_type),
                    )
                ):
                    units.append(_rent_status(unit, today))
        return {
            "release_id": snapshot.release_id if snapshot else None,
            "algorithm_version": snapshot.algorithm_version if snapshot else None,
            "rent_units": units, "traffic": {config.city_id: _traffic(snapshot, config.city_id) for config in active_configs},
        }

    return router
