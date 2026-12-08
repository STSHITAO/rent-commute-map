"""FastAPI boundary for the local rent and commute optimizer."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, TypeVar

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import field_validator

from .engine.composite_provider import CompositeRoutingProvider, MetroUnavailableError
from .engine.metro_provider import MetroNetwork, MetroRoutingProvider
from .engine.optimizer import CandidateCommunity, optimize
from .engine.valhalla_provider import (
    VALHALLA_URL,
    ValhallaResponseError,
    ValhallaRoutingProvider,
    valhalla_is_reachable,
)
from .schemas.optimize import (
    CommuteDetail,
    Community,
    OptimizeRequest,
    OptimizeResponse,
    Recommendation,
    WGS84Location,
    Workplace,
)
from .services.geo import gcj02_to_wgs84, wgs84_to_gcj02


DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "processed"
CITIES = ("shanghai", "nanjing")
logger = logging.getLogger(__name__)


class OptimizeAPIRequest(OptimizeRequest):
    """Workplace and candidate longitude/latitude use the declared input coord_type."""

    city: Literal["shanghai", "nanjing"]
    coord_type: Literal["wgs84", "gcj02"] = "wgs84"
    candidates: list[CandidateCommunity]

    @field_validator("candidates")
    @classmethod
    def unique_candidates(cls, candidates: list[CandidateCommunity]) -> list[CandidateCommunity]:
        if len({candidate.id for candidate in candidates}) != len(candidates):
            raise ValueError("Candidate community IDs must be unique.")
        return candidates


class DisplayCommunity(Community):
    gcj02_lat: float
    gcj02_lng: float


class DisplayWorkplace(Workplace):
    gcj02_lat: float
    gcj02_lng: float


class DisplayCommute(CommuteDetail):
    workplace: DisplayWorkplace


class DisplayRecommendation(Recommendation):
    community: DisplayCommunity
    commutes: list[DisplayCommute]


class OptimizeAPIResponse(OptimizeResponse):
    lowest_rent: DisplayRecommendation | None = None
    shortest_commute: DisplayRecommendation | None = None
    most_balanced: DisplayRecommendation | None = None
    best_value: DisplayRecommendation | None = None


Location = TypeVar("Location", bound=WGS84Location)


def _normalize_point(point: Location) -> Location:
    lng, lat = gcj02_to_wgs84(point.longitude, point.latitude)
    return point.model_copy(update={"longitude": lng, "latitude": lat})


def _display_point(point: WGS84Location) -> dict:
    lng, lat = wgs84_to_gcj02(point.longitude, point.latitude)
    return {**point.model_dump(), "gcj02_lat": lat, "gcj02_lng": lng}


def _serialize(result: OptimizeResponse) -> dict:
    response = {"baseline_monthly_rent": result.baseline_monthly_rent}
    for category in ("lowest_rent", "shortest_commute", "most_balanced", "best_value"):
        recommendation = getattr(result, category)
        response[category] = None
        if recommendation is None:
            continue
        response[category] = {
            **recommendation.model_dump(exclude={"community", "commutes"}),
            "community": _display_point(recommendation.community),
            "commutes": [
                {
                    "workplace": _display_point(commute.workplace),
                    "commute_minutes": commute.commute_minutes,
                }
                for commute in recommendation.commutes
            ],
        }
    return response


def create_app(data_dir: Path = DATA_DIR, *, transport: httpx.BaseTransport | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        networks = {}
        for city in CITIES:
            path = data_dir / f"metro_{city}.json"
            try:
                network = MetroNetwork.load(path)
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

    @application.post("/api/v1/optimize", response_model=OptimizeAPIResponse)
    def optimize_endpoint(body: OptimizeAPIRequest, request: Request):
        workplaces = body.workplaces
        candidates = body.candidates
        if body.coord_type == "gcj02":
            workplaces = [_normalize_point(point) for point in workplaces]
            candidates = [_normalize_point(point) for point in candidates]

        internal = OptimizeRequest(
            workplaces=workplaces,
            layout=body.layout,
            max_total_commute_minutes=body.max_total_commute_minutes,
            max_monthly_rent=body.max_monthly_rent,
        )
        targets = {
            str(index): (workplace.longitude, workplace.latitude)
            for index, workplace in enumerate(workplaces)
        }
        state = request.app.state
        network = state.metro.get(body.city)
        metro_targets = {
            str(index): targets[str(index)]
            for index, workplace in enumerate(workplaces)
            if workplace.mode == "metro"
        }
        metro = MetroRoutingProvider(network, metro_targets) if network and metro_targets else None
        road = ValhallaRoutingProvider(targets, state.valhalla)
        try:
            result = optimize(internal, candidates, CompositeRoutingProvider(metro, road))
        except MetroUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except httpx.RequestError as error:
            raise HTTPException(status_code=503, detail="Local Valhalla is unreachable.") from error
        except (httpx.HTTPStatusError, ValhallaResponseError) as error:
            raise HTTPException(status_code=502, detail="Local Valhalla could not complete routing.") from error
        return _serialize(result)

    return application


app = create_app()
