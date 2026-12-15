"""Local demo contracts. The release API keeps its strict production request schema."""

from datetime import date
from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..engine.interfaces import FareStatus
from ..services.geo import DisplayPoint
from .optimize import (
    CommunityResult,
    ContractModel,
    OptimizeRequest,
    OptimizeResponse,
    ParetoResult,
    PriceType,
    RentalType,
    ResultMetadata,
    Scheme,
    Schemes,
)
from .read_api import MetroRouteResponse

DemoLayout = Annotated[str, Field(pattern=r"^(any|[1-9][0-9]*br)$")]
PriceMode = Literal["hybrid", "observed", "area_only", "community_mean"]
Floor = Literal[0, 1, 3, 6]


class DemoRequest(OptimizeRequest):
    release_id: str | None = None
    layout: DemoLayout = "any"
    price_mode: PriceMode = "hybrid"
    min_samples: Floor | None = None

    @model_validator(mode="after")
    def sample_basis(self):
        if self.price_mode == "community_mean" and self.layout != "any":
            raise ValueError("Community means pool all layouts")
        if self.min_samples is not None and (self.min_samples == 0) != (self.price_mode == "area_only"):
            raise ValueError("Zero samples are available only in area_only")
        return self


class Quote(ContractModel):
    layout: DemoLayout
    segment: str
    source_count: int
    source_families: int
    coordinate_source: str
    method: Literal["observed", "shrunk", "thin_observed", "area_reference", "community_mean"]
    rent_mean: float | None = None
    observed_rent_median: float | None
    neighbors: int = 0
    support_n: int = 0
    max_distance_m: int = 0
    area_p25: float | None = None
    area_median: float | None = None
    area_p75: float | None = None


class DemoCommunity(Quote):
    city: str
    rental_type: RentalType
    price_type: PriceType
    community_id: str
    name: str
    district: str
    subdistrict: str | None
    point: DisplayPoint
    h3_res8: str
    rent_median: float
    rent_p25: float
    rent_p75: float
    independent_sample_count: int
    confidence: Literal["low_sample", "reference", "area_reference"]
    observed_from: date
    observed_to: date
    approved_source_ids: list[str]
    rent_version: str
    release_id: str


class DemoHome(CommunityResult, Quote):
    confidence: Literal["low_sample", "reference", "area_reference"]


class DemoScheme(Scheme):
    community: DemoHome


class DemoSchemes(Schemes):
    lowest_rent: DemoScheme | None = None
    shortest_commute: DemoScheme | None = None
    most_balanced: DemoScheme | None = None
    best_value: DemoScheme | None = None


class DemoPareto(ParetoResult):
    items: list[DemoScheme] = Field(default_factory=list, max_length=20)


class DemoMeta(ResultMetadata):
    layout: DemoLayout
    price_mode: PriceMode


class DemoCoverage(ContractModel):
    min_samples: Floor
    available_cells: int
    eligible_cells: int
    within_budget: int
    within_budget_and_home_walk: int
    feasible_count: int


class DemoResponse(OptimizeResponse):
    metadata: DemoMeta | None = None
    schemes: DemoSchemes = Field(default_factory=DemoSchemes)
    pareto: DemoPareto = Field(default_factory=DemoPareto)
    demo_coverage: DemoCoverage | None = None


class WalkInfo(ContractModel):
    model: Literal["osm_foot_network", "station_center", "detour_factor"]
    connector_m: int | None
    entrance_ref: str | None = None
    entrance_osm_id: int | None = None
    entrance_point: DisplayPoint | None = None
    station_access_minutes: float | None = None


class DemoRoute(MetroRouteResponse):
    fare_status: FareStatus | Literal["estimated"]
    station_names: dict[str, str]
    transfer_count: int | None
    estimated_billing_m: int | None
    access: dict[str, WalkInfo]
    unverified_walk_estimate_minutes: float | None
