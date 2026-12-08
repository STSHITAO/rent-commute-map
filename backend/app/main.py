"""FastAPI boundary for the local rent and commute optimizer."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

import h3
import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import Field, field_validator

from .db.rent_store import City, DataTier, RoomType, RentStore
from .engine.composite_provider import CompositeRoutingProvider, MetroUnavailableError
from .engine.metro_provider import MetroNetwork, MetroRoutingProvider
from .engine.optimizer import CandidateCommunity, optimize
from .engine.rent_optimizer import optimize_rents, resolve_room
from .engine.valhalla_provider import (
    VALHALLA_URL, ValhallaResponseError, ValhallaRoutingProvider, valhalla_is_reachable,
)
from .schemas.optimize import (
    CommuteDetail, Community, ContractModel, OptimizeRequest, OptimizeResponse,
    Recommendation, WGS84Location, Workplace,
)
from .services.geo import CoordType, to_wgs84, wgs84_to_gcj02

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "processed"
CITIES = ("shanghai", "nanjing")
logger = logging.getLogger(__name__)


class OptimizeAPIRequest(OptimizeRequest):
    """Workplace and candidate longitude/latitude use the declared input coord_type."""

    city: City
    coord_type: CoordType = "wgs84"
    candidates: list[CandidateCommunity] | None = None

    @field_validator("candidates")
    @classmethod
    def unique_candidates(cls, candidates: list[CandidateCommunity] | None):
        if candidates is not None and len({candidate.id for candidate in candidates}) != len(candidates):
            raise ValueError("Candidate community IDs must be unique.")
        return candidates


class DisplayCommunity(Community):
    gcj02_lat: float
    gcj02_lng: float
    rent_p25: float | None = None
    rent_p75: float | None = None
    sample_count: int | None = None
    nearest_station_name: str | None = None
    data_tier: DataTier | None = None


class DisplayWorkplace(Workplace):
    gcj02_lat: float
    gcj02_lng: float


class DisplayLocation(WGS84Location):
    gcj02_lat: float
    gcj02_lng: float


class DisplayCommute(CommuteDetail):
    workplace: DisplayWorkplace


class DisplayRecommendation(Recommendation):
    community: DisplayCommunity
    commutes: list[DisplayCommute]


class RentStatistics(ContractModel):
    city: City
    room_type: RoomType
    snapshot_month: str
    data_tier: DataTier
    updated_at: str
    rent_median: float
    rent_p25: float
    rent_p75: float
    sample_count: int
    community_count: int


class GridHeatmapCell(RentStatistics):
    h3_cell: str
    center_lat: float
    center_lng: float
    gcj02_boundary: list[tuple[float, float]]
    district: str
    is_smoothed: bool
    total_commute_minutes: float | None = None
    monthly_rent_savings: float | None = None
    feasible: bool | None = None


class StationHeatmapPoint(RentStatistics):
    station_id: str
    station_name: str
    lat: float
    lng: float
    gcj02_lat: float
    gcj02_lng: float


class CityHeatmap(ContractModel):
    city: City
    room_type: RoomType
    snapshot_month: str | None
    data_tier: DataTier | None
    coarse_heatmap: list[GridHeatmapCell]
    station_heatmap: list[StationHeatmapPoint]


class OptimizeAPIResponse(OptimizeResponse):
    lowest_rent: DisplayRecommendation | None = None
    shortest_commute: DisplayRecommendation | None = None
    most_balanced: DisplayRecommendation | None = None
    best_value: DisplayRecommendation | None = None
    midpoint: DisplayLocation | None = None
    coarse_heatmap: list[GridHeatmapCell] = Field(default_factory=list)
    pareto_frontier: list[DisplayRecommendation] = Field(default_factory=list)
    snapshot_month: str | None = None
    data_tier: DataTier | None = None


Location = TypeVar("Location", bound=WGS84Location)


def _normalize_point(point: Location, coord_type: CoordType) -> Location:
    lng, lat = to_wgs84(point.longitude, point.latitude, coord_type)
    return point.model_copy(update={"longitude": lng, "latitude": lat})


def _display_point(point: WGS84Location) -> dict:
    lng, lat = wgs84_to_gcj02(point.longitude, point.latitude)
    return {**point.model_dump(), "gcj02_lat": lat, "gcj02_lng": lng}


def _grid_display(row: dict) -> dict:
    boundary = []
    for lat, lng in h3.cell_to_boundary(row["h3_cell"]):
        display_lng, display_lat = wgs84_to_gcj02(lng, lat)
        boundary.append((display_lat, display_lng))
    return {**row, "gcj02_boundary": boundary, "is_smoothed": bool(row["is_smoothed"])}


def _station_display(row: dict) -> dict:
    lng, lat = wgs84_to_gcj02(row["lng"], row["lat"])
    return {**row, "gcj02_lat": lat, "gcj02_lng": lng}


def _recommendation_display(recommendation: Recommendation, statistics: dict) -> dict:
    community = _display_point(recommendation.community)
    if row := statistics.get(recommendation.community.id):
        community.update({
            key: row[key]
            for key in ("rent_p25", "rent_p75", "sample_count", "nearest_station_name", "data_tier")
        })
    return {
        **recommendation.model_dump(exclude={"community", "commutes"}),
        "community": community,
        "commutes": [
            {"workplace": _display_point(commute.workplace), "commute_minutes": commute.commute_minutes}
            for commute in recommendation.commutes
        ],
    }


def _serialize(result: OptimizeResponse, statistics: dict | None = None) -> dict:
    response = {"baseline_monthly_rent": result.baseline_monthly_rent}
    for category in ("lowest_rent", "shortest_commute", "most_balanced", "best_value"):
        recommendation = getattr(result, category)
        response[category] = (
            _recommendation_display(recommendation, statistics or {}) if recommendation else None
        )
    return response


def _routing(state, city, workplaces):
    targets = {
        str(index): (workplace.longitude, workplace.latitude)
        for index, workplace in enumerate(workplaces)
    }
    metro_targets = {
        str(index): targets[str(index)]
        for index, workplace in enumerate(workplaces)
        if workplace.mode == "metro"
    }
    network = state.metro.get(city)
    metro = MetroRoutingProvider(network, metro_targets) if network and metro_targets else None
    return CompositeRoutingProvider(metro, ValhallaRoutingProvider(targets, state.valhalla))


def create_app(data_dir: Path = DATA_DIR, *, transport: httpx.BaseTransport | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        networks = {}
        for city in CITIES:
            try:
                network = MetroNetwork.load(data_dir / f"metro_{city}.json")
                if network.city != city:
                    raise ValueError(f"Matrix city {network.city} does not match {city}")
                networks[city] = network
            except FileNotFoundError:
                logger.warning("Metro matrix missing for %s", city)
            except (OSError, KeyError, ValueError, TypeError):
                logger.exception("Could not load metro matrix for %s", city)

        with httpx.Client(
            base_url=VALHALLA_URL, timeout=10, trust_env=False, transport=transport
        ) as client:
            application.state.valhalla = client
            application.state.metro = networks
            application.state.rents = RentStore(data_dir / "rent_map.db")
            yield

    application = FastAPI(title="Rent and Commute Optimization", lifespan=lifespan)

    @application.get("/health")
    def health(request: Request):
        state = request.app.state
        accessible = valhalla_is_reachable(state.valhalla)
        return {
            "status": "ok" if accessible and len(state.metro) == len(CITIES) else "degraded",
            "valhalla_reachable": accessible,
            "metro": {city: state.metro[city].stats if city in state.metro else None for city in CITIES},
        }

    @application.get(
        "/api/v1/cities/{city}/heatmap", response_model=CityHeatmap, response_model_exclude_unset=True,
    )
    def city_heatmap(city: City, request: Request, room_type: RoomType = "2br"):
        with request.app.state.rents.snapshot(city, room_type) as snapshot:
            grids = snapshot.grids() if snapshot else []
            stations = snapshot.stations() if snapshot else []
            month = snapshot.month if snapshot else None
            tier = snapshot.data_tier if snapshot else None
        return {
            "city": city, "room_type": room_type, "snapshot_month": month, "data_tier": tier,
            "coarse_heatmap": [_grid_display(row) for row in grids],
            "station_heatmap": [_station_display(row) for row in stations],
        }

    @application.post(
        "/api/v1/optimize", response_model=OptimizeAPIResponse, response_model_exclude_unset=True,
    )
    def optimize_endpoint(body: OptimizeAPIRequest, request: Request):
        workplaces = body.workplaces
        candidates = body.candidates
        if body.coord_type != "wgs84":
            workplaces = [_normalize_point(point, body.coord_type) for point in workplaces]
            if candidates is not None:
                candidates = [_normalize_point(point, body.coord_type) for point in candidates]

        internal = OptimizeRequest(
            workplaces=workplaces, layout=body.layout,
            max_total_commute_minutes=body.max_total_commute_minutes, max_monthly_rent=body.max_monthly_rent,
        )
        state = request.app.state
        routing = _routing(state, body.city, workplaces)
        try:
            if candidates is not None:
                return _serialize(optimize(internal, candidates, routing))

            try:
                room = resolve_room(body.layout)
            except KeyError as error:
                raise HTTPException(status_code=422, detail="Database mode requires layout 1br, 2br or 3br.") from error
            with state.rents.snapshot(body.city, room) as snapshot:
                result = optimize_rents(internal, snapshot, routing)
                month = snapshot.month if snapshot else None
                tier = snapshot.data_tier if snapshot else None
        except MetroUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except httpx.RequestError as error:
            raise HTTPException(status_code=503, detail="Local Valhalla is unreachable.") from error
        except (httpx.HTTPStatusError, ValhallaResponseError) as error:
            raise HTTPException(status_code=502, detail="Local Valhalla could not complete routing.") from error

        return {
            **_serialize(result.result, result.community_stats),
            "snapshot_month": month, "data_tier": tier, "midpoint": _display_point(result.midpoint),
            "coarse_heatmap": [_grid_display(row) for row in result.coarse_heatmap],
            "pareto_frontier": [
                _recommendation_display(row, result.community_stats) for row in result.frontier
            ],
        }

    return application


app = create_app()
