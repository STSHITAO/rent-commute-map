"""Local-only demo using the same /api/v1 contracts as the mini-program backend."""

import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from statistics import median
from typing import Annotated

from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config.city_config import CityId, Latitude, Longitude
from .demo_data import ALGORITHM, DemoCatalog
from .engine.interfaces import RoutingUnavailable, fare_fen_to_yuan
from .engine.moving_baseline import MovingBaselineRequired
from .engine.rent_optimizer import effective_constraints, optimize_rents
from .read_api import _bbox, _boundary, _error, _grid_display, _intersects
from .schemas.demo import (
    DemoCommunity,
    DemoCoverage,
    DemoHome,
    DemoLayout,
    DemoMeta,
    DemoPareto,
    DemoRequest,
    DemoResponse,
    DemoRoute,
    DemoScheme,
    DemoSchemes,
    PriceMode,
)
from .schemas.optimize import (
    Issue,
    OptimizeResponse,
    PriceType,
    RentalType,
)
from .schemas.optimize_output import render_optimize
from .schemas.read_api import MetroRouteRequest, PlaceSearchResponse, RouteVersions
from .services.geo import wgs84_to_gcj02
from .services.privacy import PrivateAccessLogFilter


def select_rows(city, layout, rental, price, mode, floor, target=None):
    """Filter before selection. Same home, same routes: the cheaper unit weakly dominates."""
    if floor is None:
        floor = 0 if mode == "area_only" else 1
    if floor not in (0, 1, 3, 6) or (floor == 0) != (mode == "area_only"):
        raise _error(422, "SAMPLE_BASIS_CONFLICT")
    pool = getattr(city, "area_groups", {}) if mode == "area_only" else city.groups
    if mode == "community_mean":
        if layout != "any":
            raise _error(422, "COMMUNITY_MEAN_REQUIRES_ANY_LAYOUT")
        pool = getattr(city, "mean_groups", {})
    available, picked, quotes = set(), {}, {}
    for key, bucket in sorted(pool.items()):
        if (layout not in {"any", key[0]}) or key[1:] != (rental, price):
            continue
        rows = bucket.values() if target is None else ([bucket[target]] if target in bucket else [])
        for home in rows:
            cid = home.id
            available.add(cid)
            if home.independent_sample_count < floor:
                continue
            info = dict(city.info[key, cid])
            info.setdefault("method", "observed")
            info.setdefault("observed_rent_median", home.rent)
            if mode == "observed" and info["method"] == "shrunk":
                home = replace(home, rent=info["observed_rent_median"])
                info.update(method="thin_observed", neighbors=0, support_n=0, max_distance_m=0)
            prev = picked.get(cid)
            if prev and (prev.rent, -prev.independent_sample_count) <= (
                home.rent,
                -home.independent_sample_count,
            ):
                continue
            picked[cid] = home
            quotes[cid] = dict(layout=key[0], **info)
    return picked, quotes, len(available), floor


def _quoted(scheme, quotes):
    if scheme is None:
        return None
    home = scheme.community
    fields = dict(home)
    info = quotes[home.id]
    if info["method"] == "community_mean":
        # The optimizer used the mean. Keep the actual median in its own API field.
        fields["rent_median"] = info["observed_rent_median"]
    if info["method"] == "area_reference":
        fields["confidence"] = "area_reference"
    return DemoScheme(**{**dict(scheme), "community": DemoHome(**fields, **info)})


def _check(catalog, version):
    if version is not None and version != catalog.release_id:
        raise _error(409, "RELEASE_ID_MISMATCH")


def _city(catalog, city, version):
    _check(catalog, version)
    result = catalog.cities.get(city)
    if not result:
        raise _error(404, "UNKNOWN_CITY")
    return result


def _run(catalog, body, *, price_view=None):
    def failure(status, reason):
        return DemoResponse(
            status=status, reason_code=reason, effective_constraints=effective_constraints(body)
        )

    _check(catalog, body.release_id)
    city = catalog.cities.get(body.city)
    if not city:
        return failure("INVALID_INPUT", "UNKNOWN_CITY")
    try:
        works = [w.as_wgs84() for w in body.ordered_workplaces]
        if body.moving and body.moving.current_home:
            body.moving.current_home.as_wgs84()
    except ValueError:
        return failure("INVALID_INPUT", "INVALID_COORDINATES")
    if not all(city.cfg.contains_point(p) for p in works):
        return failure("OUTSIDE_SERVICE_AREA", "WORKPLACE_OUTSIDE_SERVICE_AREA")
    if price_view and body.price_mode == "community_mean":
        city = price_view(city, body.rental_type)
    picked, quotes, available, floor = select_rows(
        city, body.layout, body.rental_type, body.price_type, body.price_mode, body.min_samples
    )
    if not available:
        return failure("INSUFFICIENT_DATA", "UNIT_NOT_OPEN")
    rows = list(picked.values())
    affordable = [c for c in rows if c.rent <= body.max_monthly_rent]
    walk_limit = body.max_home_walk_minutes
    counts = dict(
        min_samples=floor,
        available_cells=available,
        eligible_cells=len(rows),
        within_budget=len(affordable),
        within_budget_and_home_walk=sum(
            float(city.routing.access.walks(h.point, walk_limit).min()) <= walk_limit for h in affordable
        ),
    )
    if not rows:
        return failure("INSUFFICIENT_DATA", "NO_QUALIFIED_COMMUNITIES").model_copy(
            update={"demo_coverage": DemoCoverage(**counts, feasible_count=0)}
        )
    try:
        outcome = optimize_rents(body, city.cfg, rows, city.routing, works, debug=True)
    except MovingBaselineRequired:
        return failure("INVALID_INPUT", "MOVING_BASELINE_REQUIRED")
    except OverflowError:
        return failure("INVALID_INPUT", "COST_OUT_OF_RANGE")
    except RoutingUnavailable:
        return failure("ROUTING_UNAVAILABLE", "METRO_UNAVAILABLE")
    meta = DemoMeta(
        price_mode=body.price_mode,
        city=body.city,
        layout=body.layout,
        rental_type=body.rental_type,
        price_type=body.price_type,
        release_id=catalog.release_id,
        rent_version=city.rent_version,
        algorithm_version=ALGORITHM,
        metro_version=city.traffic["metro_version"],
        access_version=city.traffic["access_version"],
        fare_version=city.traffic["fare_version"],
        coverage_metro_version=city.traffic["metro_version"],
        observed_from=min(c.observed_from for c in rows),
        observed_to=max(c.observed_to for c in rows),
        optimality_scope="demo_subset",
        coverage=city.coverage(rows),
    )
    result = render_optimize(body, outcome, meta, debug=True)
    warnings = set(result.metadata.warnings) - {"DEBUG_CANDIDATES"}
    warnings.update(
        {
            "DEMO_PARTIAL_COVERAGE",
            "ASKING_RENT_ONLY",
            "FARE_ESTIMATED",
            "WALK_ACCESS_ESTIMATED",
            "TRANSFER_ESTIMATED",
        }
    )
    if body.price_mode == "area_only":
        warnings.update({"NO_LOCAL_LISTINGS", "AREA_REFERENCE_ONLY"})
        warnings.discard("ASKING_RENT_ONLY")
    elif any(c.confidence == "low_sample" for c in rows):
        warnings.add("INCLUDES_LOW_SAMPLE")
    if any(q["method"] == "shrunk" for q in quotes.values()):
        warnings.add("INCLUDES_ESTIMATED_RENT")
    if body.rental_type == "shared":
        warnings.add("ONE_RENTED_ROOM")
    for ranked in [*outcome.search.schemes.values(), *outcome.search.pareto]:
        for work, route in zip(works, ranked.routes, strict=True):
            if any(
                city.routing.access.uses_fallback(point, station)
                for point, station in [
                    (ranked.candidate.point, route.board_station_id),
                    (work, route.alight_station_id),
                ]
            ):
                warnings.add("WALK_DETOUR_FALLBACK")
    meta = result.metadata.model_copy(
        update={"optimality_scope": "demo_subset", "warnings": sorted(warnings)}
    )
    updates = dict(
        metadata=meta,
        schemes=DemoSchemes(**{key: _quoted(s, quotes) for key, s in dict(result.schemes).items()}),
        pareto=DemoPareto(
            **{**dict(result.pareto), "items": [_quoted(s, quotes) for s in result.pareto.items]}
        ),
    )
    if result.diagnostics:
        updates["diagnostics"] = result.diagnostics.model_copy(
            update={
                "alternatives": [
                    a.model_copy(update={"recomputed_scope": "demo_subset"})
                    for a in result.diagnostics.alternatives
                ]
            }
        )
    return DemoResponse(
        **{**dict(result), **updates},
        demo_coverage=DemoCoverage(**counts, feasible_count=meta.feasible_count),
    )


def _detail(catalog, body):
    city = _city(catalog, body.city, body.release_id)
    home = city.points.get(body.community_id)
    if home is None:
        raise _error(404, "COMMUNITY_NOT_FOUND")
    try:
        dest = body.workplace.as_wgs84()
    except ValueError as exc:
        raise _error(422, "INVALID_COORDINATES") from exc
    if not city.cfg.contains_point(dest):
        raise _error(422, "WORKPLACE_OUTSIDE_SERVICE_AREA")
    (result,) = city.routing.evaluate_many(
        [home],
        dest,
        max_home_walk_minutes=body.max_home_walk_minutes,
        max_commute_minutes=body.workplace.max_commute_minutes,
    )
    if result.status == "failed":
        raise _error(503, "METRO_UNAVAILABLE")
    route = result.route
    if body.route_id is not None and (not route or body.route_id != route.route_id):
        raise _error(409, "ROUTE_ID_MISMATCH")
    access, names, warnings = {}, {}, set(result.warnings)
    meters = None
    if result.unverified_direct_walk:
        warnings.add("DIRECT_WALK_UNVERIFIED")
    if route:
        board, alight = route.board_station_id, route.alight_station_id
        access = {
            "home": city.routing.access.describe(home, board, route.home_walk_minutes),
            "work": city.routing.access.describe(dest, alight, route.work_walk_minutes),
        }
        names = {
            sid: city.station_names[sid]
            for seg in route.segments
            for sid in (seg.from_station_id, seg.to_station_id)
            if sid
        }
        warnings.update({"WALK_ACCESS_ESTIMATED", "TRANSFER_ESTIMATED"})
        if any(s["model"] == "detour_factor" for s in access.values()):
            warnings.add("WALK_DETOUR_FALLBACK")
        if route.fare.status == "estimated":
            warnings.add("FARE_ESTIMATED")
            meters = round(city.graph.meters[city.graph.index[board], city.graph.index[alight]])
    unverified = result.unverified_direct_walk
    return DemoRoute(
        release_id=catalog.release_id,
        route_id=route.route_id if route else None,
        status="ok" if route else "unverified" if unverified else "unreachable",
        estimate_status=route.estimate_status if route else "unverified" if unverified else None,
        segments=list(route.segments) if route else [],
        station_names=names,
        transfer_count=sum(s.kind == "transfer" for s in route.segments) if route else None,
        estimated_billing_m=meters,
        access=access,
        one_way_minutes=route.minutes if route else None,
        one_way_fare=fare_fen_to_yuan(route.fare.fare_fen) if route else None,
        fare_status=route.fare.status if route else "unknown",
        fare_order_verified=route.fare_order_verified if route else None,
        fare_evidence_id=route.fare.evidence_id if route else None,
        unverified_direct_walk=unverified,
        warnings=sorted(warnings),
        unverified_walk_estimate_minutes=(city.routing.access.walk_hint(home, dest) if unverified else None),
        versions=RouteVersions(
            release_id=catalog.release_id,
            algorithm_version=ALGORITHM,
            **{k: v for k, v in city.traffic.items() if k != "places_version"},
        ),
    )


def _summary(rows):
    return dict(
        coverage="reference",
        rent_median=median(r.rent for r in rows),
        rent_p25=None,
        rent_p75=None,
        community_count=len(rows),
        independent_sample_count=sum(r.independent_sample_count for r in rows),
    )


def create_demo_app(loader=DemoCatalog, *, price_view=None, on_close=None):
    @asynccontextmanager
    async def lifespan(application):
        application.state.demo = loader()
        log = logging.getLogger("uvicorn.access")
        privacy = PrivateAccessLogFilter()
        log.addFilter(privacy)
        try:
            yield
        finally:
            log.removeFilter(privacy)
            if on_close:
                on_close()

    api = FastAPI(
        title="住哪划算 · 双城本地 Demo",
        version="1.1.0",
        lifespan=lifespan,
        description="研究样本，挂牌月租按元，通勤按单程分钟，票价与步行均为模型估计。",
    )

    @api.middleware("http")
    async def privacy(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Data-Tier"] = "local-demo"
        return response

    @api.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        safe = set(DemoRequest.model_fields) | {
            "workplace_id",
            "lat",
            "lng",
            "max_commute_minutes",
            "coord_type",
        }
        issues = [
            Issue(code=e["type"], field=next((k for k in reversed(e["loc"]) if k in safe), None))
            for e in exc.errors()
        ]
        error = OptimizeResponse(status="INVALID_INPUT", reason_code="REQUEST_VALIDATION", issues=issues)
        return JSONResponse(status_code=422, content=error.model_dump(mode="json"))

    @api.get("/health")
    def health():
        data = api.state.demo
        return dict(
            ready=True,
            production_ready=False,
            data_tier="local-demo",
            release_id=data.release_id,
            cities=list(data.cities),
        )

    @api.get("/api/v1/cities")
    def cities(release_id: str | None = None):
        data = api.state.demo
        _check(data, release_id)
        return dict(
            release_id=data.release_id,
            data_tier="local-demo",
            cities=[
                dict(
                    city=k,
                    display_name=c.cfg.display_name,
                    service_area=c.cfg.service_area.model_dump(exclude={"path"}),
                    open_layouts=sorted({key[0] for key in c.groups if key[1] == "entire"}),
                    modes=["metro"],
                    default_layout="any",
                    price_modes=["hybrid", "observed", "area_only"]
                    + (["community_mean"] if getattr(c, "mean_groups", {}) else []),
                    mean_stats=getattr(c, "mean_stats", None),
                    rent_units=c.units,
                    **c.traffic,
                )
                for k, c in data.cities.items()
            ],
        )

    @api.get("/api/v1/places/search", response_model=PlaceSearchResponse)
    def places(
        city: CityId,
        q: Annotated[str, Query(max_length=128)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        release_id: str | None = None,
    ):
        data = api.state.demo
        c = _city(data, city, release_id)
        return dict(
            release_id=data.release_id, places_version=c.traffic["places_version"], items=c.search(q, limit)
        )

    @api.post("/api/v1/optimize", response_model=DemoResponse)
    def optimize(body: DemoRequest, response: Response):
        result = _run(api.state.demo, body, price_view=price_view)
        response.status_code = {"INVALID_INPUT": 422, "ROUTING_UNAVAILABLE": 503}.get(result.status, 200)
        return result

    @api.post("/api/v1/routes/metro", response_model=DemoRoute)
    def route(body: MetroRouteRequest):
        return _detail(api.state.demo, body)

    @api.get("/api/v1/communities/{id}", response_model=DemoCommunity)
    def community(
        id: str,
        city: CityId,
        layout: DemoLayout = "any",
        rental_type: RentalType = "entire",
        price_mode: PriceMode = "hybrid",
        min_samples: int | None = None,
        price_type: PriceType = "listing",
        release_id: str | None = None,
        rent_version: str | None = None,
    ):
        data = api.state.demo
        c = _city(data, city, release_id)
        if price_view and price_mode == "community_mean":
            c = price_view(c, rental_type, rent_version)
        selected, quotes, _, _ = select_rows(c, layout, rental_type, price_type, price_mode, min_samples, id)
        h = selected.get(id)
        if h is None:
            raise _error(404, "COMMUNITY_UNIT_NOT_FOUND")
        return dict(
            city=city,
            rental_type=rental_type,
            price_type=price_type,
            community_id=id,
            name=h.name,
            district=h.district,
            subdistrict=None,
            point=wgs84_to_gcj02(h.point),
            h3_res8=h.h3_cell,
            rent_median=quotes[id]["observed_rent_median"] if price_mode == "community_mean" else h.rent,
            rent_p25=h.rent_p25,
            rent_p75=h.rent_p75,
            independent_sample_count=h.independent_sample_count,
            confidence="area_reference" if price_mode == "area_only" else h.confidence,
            observed_from=h.observed_from,
            observed_to=h.observed_to,
            approved_source_ids=[],
            rent_version=c.rent_version,
            release_id=data.release_id,
            **quotes[id],
        )

    @api.get("/api/v1/data/status")
    def status(
        city: CityId | None = None,
        layout: DemoLayout | None = None,
        rental_type: RentalType | None = None,
        price_type: PriceType | None = None,
        release_id: str | None = None,
    ):
        data = api.state.demo
        _check(data, release_id)
        cities = {city: _city(data, city, release_id)} if city else data.cities
        return dict(
            release_id=data.release_id,
            algorithm_version=ALGORITHM,
            data_tier="local-demo",
            attribution="© OpenStreetMap contributors, ODbL, https://www.openstreetmap.org/copyright",
            traffic={
                key: dict(
                    **c.traffic,
                    **c.graph.stats,
                    places=len(c.places),
                    communities=c.observed_count,
                    area_references=getattr(c, "area_count", len(c.points) - c.observed_count),
                    mean_stats=getattr(c, "mean_stats", None),
                    fare_source=c.cfg.fare.source_url,
                    fare_status="estimated",
                )
                for key, c in cities.items()
            },
            rent_units=[
                u
                for c in cities.values()
                for u in c.units
                if all(
                    v is None or u[k] == v
                    for k, v in [
                        ("layout", None if layout == "any" else layout),
                        ("rental_type", rental_type),
                        ("price_type", price_type),
                    ]
                )
            ],
        )

    @api.get("/api/v1/cities/{city}/heatmap")
    def heatmap(
        city: CityId,
        room_type: DemoLayout = "any",
        rental_type: RentalType = "entire",
        price_mode: PriceMode = "hybrid",
        min_samples: int | None = None,
        price_type: PriceType = "listing",
        release_id: str | None = None,
        rent_version: str | None = None,
        west_lng: Longitude | None = None,
        south_lat: Latitude | None = None,
        east_lng: Longitude | None = None,
        north_lat: Latitude | None = None,
    ):
        data = api.state.demo
        c = _city(data, city, release_id)
        if price_view and price_mode == "community_mean":
            c = price_view(c, rental_type, rent_version)
        bbox = _bbox(west_lng, south_lat, east_lng, north_lat)
        grids, stations = defaultdict(list), defaultdict(list)
        selected, _, _, floor = select_rows(c, room_type, rental_type, price_type, price_mode, min_samples)
        for house in selected.values():
            grids[house.h3_cell].append(house)
            limit = c.cfg.access.coverage_walk_minutes
            times = c.routing.access.walks(house.point, limit)
            for i in (times <= limit).nonzero()[0]:
                stations[c.graph.stations[i]].append(house)
        coarse = []
        for cell, rows in sorted(grids.items()):
            row = dict(h3_cell=cell, **_summary(rows))
            boundary = _boundary(row)
            if _intersects(boundary, bbox):
                coarse.append(_grid_display(row, boundary))
        return dict(
            city=city,
            room_type=room_type,
            rental_type=rental_type,
            price_type=price_type,
            price_mode=price_mode,
            min_samples=floor,
            release_id=data.release_id,
            rent_version=c.rent_version,
            **c.traffic,
            coarse_heatmap=coarse,
            station_heatmap=[
                dict(
                    station_id=s.station_id,
                    station_name=s.name,
                    point=wgs84_to_gcj02(s.point),
                    **_summary(rows),
                )
                for s, rows in stations.items()
                if not bbox or bbox.contains_point(s.point)
            ],
        )

    return api


app = create_demo_app()
