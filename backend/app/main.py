"""FastAPI MVP entry point. All request-time data and routing are local."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

import h3
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config.city_config import CityConfig, CityConfigRegistry
from .db.release_reader import Clock, LocalReleaseSource, ReleaseSnapshot, ReleaseSource, ReleaseUnavailable, local_today
from .engine.interfaces import MetroPlanner, RoutingUnavailable
from .engine.metro_provider import MetroNetwork, MetroProvider
from .engine.moving_baseline import MovingBaselineRequired
from .engine.optimizer import CandidateCommunity
from .engine.rent_optimizer import effective_constraints, matches_request, optimize_rents
from .read_api import read_router
from .schemas.optimize import DebugOptimizeRequest, Issue, OptimizeRequest, OptimizeResponse
from .schemas.optimize_output import release_metadata, render_optimize
from .services.privacy import PrivateAccessLogFilter


ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data" / "processed"
RoutingFactory = Callable[[CityConfig, ReleaseSnapshot | None], MetroPlanner | None]
LOG = logging.getLogger(__name__)
SAFE_FIELDS = frozenset(
    OptimizeRequest.model_fields.keys()
    | {"candidates", "workplace_id", "lat", "lng", "coord_type", "max_commute_minutes"}
)


def _http_status(body: OptimizeResponse) -> int:
    return {"INVALID_INPUT": 422, "ROUTING_UNAVAILABLE": 503}.get(body.status, 200)


def create_app(
    data_dir: Path = DATA_DIR, *, registry: CityConfigRegistry | None = None,
    release_source: ReleaseSource | None = None, routing_factory: RoutingFactory | None = None,
    clock: Clock = local_today, debug_allow_candidates: bool = False,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        configs = registry if registry is not None else CityConfigRegistry.load()
        application.state.configs = configs
        application.state.release_source = release_source if release_source is not None else LocalReleaseSource(data_dir.parent.parent)
        networks = {}
        for city in configs:
            path = data_dir / f"metro_{city}.json"
            if path.is_file():
                try:
                    network = MetroNetwork.load(path)
                    if network.city != city:
                        raise ValueError("Metro city mismatch")
                    networks[city] = network
                except (OSError, ValueError, TypeError, KeyError):
                    LOG.warning("Local validation metro artifact could not be loaded", extra={"city_id": city})
        application.state.validation_networks = networks

        access_log = logging.getLogger("uvicorn.access")
        access_filter = PrivateAccessLogFilter()
        access_log.addFilter(access_filter)
        try:
            yield
        finally:
            access_log.removeFilter(access_filter)

    application = FastAPI(title="Rent and Commute Optimization", lifespan=lifespan)

    @application.middleware("http")
    async def private_responses(request: Request, call_next):
        response = await call_next(request)
        if request.url.path in ("/api/v1/optimize", "/api/v1/routes/metro", "/api/v1/places/search"):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        issues = [
            Issue(code=entry["type"], field=next((
                item for item in reversed(entry["loc"]) if isinstance(item, str) and item in SAFE_FIELDS
            ), None))
            for entry in error.errors()
        ]
        body = OptimizeResponse(status="INVALID_INPUT", reason_code="REQUEST_VALIDATION", issues=issues)
        return JSONResponse(status_code=422, content=body.model_dump(mode="json"))

    def routing_for(request: Request, config: CityConfig, snapshot: ReleaseSnapshot | None):
        if routing_factory:
            return routing_factory(config, snapshot)
        network = (
            snapshot.metro_network(config.city_id) if snapshot
            else request.app.state.validation_networks.get(config.city_id)
        )
        fare_for = getattr(snapshot, "fare_provider", None)
        access_for = getattr(snapshot, "access_index", None)
        return MetroProvider(
            network, config, fare_provider=fare_for(config.city_id) if fare_for else None,
            access_index=access_for(config.city_id) if access_for else None,
        ) if network is not None else None

    def optimize_request(request: Request, body: OptimizeRequest, debug=None) -> OptimizeResponse:
        def respond(status, reason, metadata=None):
            return OptimizeResponse(
                status=status, reason_code=reason, metadata=metadata, effective_constraints=effective_constraints(body),
            )

        config = request.app.state.configs.get(body.city)
        if config is None:
            return respond("INVALID_INPUT", "UNKNOWN_CITY")
        try:
            works = [work.as_wgs84() for work in body.ordered_workplaces]
            if body.moving and body.moving.current_home:
                body.moving.current_home.as_wgs84()
            if not all(config.contains_point(point) for point in works):
                return respond("OUTSIDE_SERVICE_AREA", "WORKPLACE_OUTSIDE_SERVICE_AREA")
        except ValueError:
            return respond("INVALID_INPUT", "INVALID_COORDINATES")
        if (body.rental_type, body.price_type) != ("entire", "listing"):
            return respond("INSUFFICIENT_DATA", "UNIT_NOT_OPEN")
        snapshot = unit = freshness = None

        try:
            if debug is not None:
                if body.layout not in config.validation_layouts:
                    return respond("INSUFFICIENT_DATA", "UNIT_NOT_OPEN")
                candidates = []
                for item in debug:
                    point = item.as_wgs84()
                    candidates.append(CandidateCommunity(
                        id=item.id, name=item.name, district=item.district, point=point, rent=item.rent_median,
                        h3_cell=h3.latlng_to_cell(point.lat, point.lng, 8), confidence="debug",
                    ))
            else:
                if config.service_area.status != "verified" or not config.open_layouts:
                    return respond("INSUFFICIENT_DATA", "CITY_NOT_OPEN")
                if body.layout not in config.open_layouts:
                    return respond("INSUFFICIENT_DATA", "UNIT_NOT_OPEN")
                snapshot = request.app.state.release_source.pin()
                if snapshot is None:
                    return respond("INSUFFICIENT_DATA", "NO_ACTIVE_RELEASE")
                unit = next((unit for unit in snapshot.units if matches_request(unit, body) and unit.accepted), None)
                if unit is None:
                    return respond("INSUFFICIENT_DATA", "UNIT_NOT_OPEN")
                freshness = unit.freshness(clock(config))
                if freshness == "stale":
                    return respond("INSUFFICIENT_DATA", "UNIT_STALE", release_metadata(body, snapshot, unit, freshness))
                candidates = snapshot.candidates(unit)
            metadata = release_metadata(body, snapshot, unit, freshness)
            if not candidates:
                return respond("INSUFFICIENT_DATA", "NO_QUALIFIED_COMMUNITIES", metadata)
            routing = routing_for(request, config, snapshot)
            if routing is None:
                return respond("ROUTING_UNAVAILABLE", "METRO_UNAVAILABLE", metadata)
            return render_optimize(
                body, optimize_rents(body, config, candidates, routing, works, debug=debug is not None),
                metadata, debug=debug is not None,
            )
        except ReleaseUnavailable:
            return respond("INSUFFICIENT_DATA", "RELEASE_UNAVAILABLE")
        except RoutingUnavailable:
            return respond("ROUTING_UNAVAILABLE", "METRO_UNAVAILABLE")
        except MovingBaselineRequired:
            return respond("INVALID_INPUT", "MOVING_BASELINE_REQUIRED")
        except OverflowError:
            return respond("INVALID_INPUT", "COST_OUT_OF_RANGE")
        except ValueError:
            if debug is not None:
                return respond("INVALID_INPUT", "INVALID_DEBUG_CANDIDATES")
            return respond("INSUFFICIENT_DATA", "RELEASE_UNAVAILABLE")

    if debug_allow_candidates:
        @application.post("/api/v1/optimize", response_model=OptimizeResponse)
        def optimize_endpoint_debug(body: DebugOptimizeRequest, request: Request, response: Response):
            result = optimize_request(request, body, body.candidates)
            response.status_code = _http_status(result)
            return result
    else:
        @application.post("/api/v1/optimize", response_model=OptimizeResponse)
        def optimize_endpoint(body: OptimizeRequest, request: Request, response: Response):
            result = optimize_request(request, body)
            response.status_code = _http_status(result)
            return result

    @application.get("/health")
    def health(request: Request, response: Response):
        state = request.app.state
        try:
            snapshot = state.release_source.pin()
            release_status = "loaded" if snapshot else "missing"
        except ReleaseUnavailable:
            snapshot, release_status = None, "invalid"
        cities = []
        for config in state.configs.values():
            units = (unit for unit in snapshot.units if unit.city == config.city_id) if snapshot else ()
            opened = set()
            try:
                for unit in units:
                    if (
                        unit.accepted and unit.coverage.qualified_communities
                        and (unit.rental_type, unit.price_type) == ("entire", "listing")
                        and unit.layout in config.open_layouts and unit.freshness(clock(config)) != "stale"
                    ):
                        opened.add(unit.layout)
                traffic = routing_for(request, config, snapshot) is not None
            except (RoutingUnavailable, ReleaseUnavailable):
                opened.clear()
                traffic = False
            cities.append({
                "city": config.city_id, "open_layouts": sorted(opened),
                "rent_status": "available" if opened else release_status,
                "traffic_status": "available" if traffic else "unavailable",
            })
        ready = any(city["open_layouts"] and city["traffic_status"] == "available" for city in cities)
        response.status_code = 200 if ready else 503
        return {"ready": ready, "release_id": snapshot.release_id if snapshot else None, "cities": cities}

    application.include_router(read_router(clock, routing_for))
    return application


app = create_app()
