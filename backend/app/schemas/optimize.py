"""Strict MVP optimization request and response models."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..config.city_config import CityId, Latitude, Layout, Longitude, Nonnegative
from ..services.geo import CoordType, Coordinates, DisplayPoint, Point, to_wgs84


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
WorkplaceId = Literal["A", "B"]
ModeType = Literal["single", "couple"]
RentalType = Literal["entire", "shared", "serviced_apartment"]
PriceType = Literal["listing", "transaction"]
OptimizeStatus = Literal[
    "OK", "NO_FEASIBLE", "INSUFFICIENT_DATA", "OUTSIDE_SERVICE_AREA",
    "ROUTING_UNAVAILABLE", "PARTIAL_ROUTING", "INVALID_INPUT",
]
Freshness = Literal["current", "warning", "stale"]


class ContractModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)


class PointInput(ContractModel):
    lat: Latitude
    lng: Longitude
    coord_type: CoordType

    def as_wgs84(self) -> Point:
        return to_wgs84(Coordinates(lat=self.lat, lng=self.lng), self.coord_type)


class Workplace(PointInput):
    workplace_id: WorkplaceId
    name: Name
    max_commute_minutes: Nonnegative
    commuting_days_per_month: int = Field(default=22, ge=0, le=31)
    time_value_yuan_per_hour: Nonnegative = 0


class ActualCommute(ContractModel):
    workplace_id: WorkplaceId
    one_way_minutes: Nonnegative | None = None
    monthly_fare: Nonnegative | None = None


class MovingCosts(ContractModel):
    moving_fee: Nonnegative | None = None
    agency_fee: Nonnegative | None = None
    early_termination_penalty: Nonnegative = 0
    overlap_extra_cost: Nonnegative = 0
    other_nonrefundable_loss: Nonnegative | None = None
    deposit_loss: Nonnegative = 0
    refundable_deposit: Nonnegative | None = None


class MovingInput(ContractModel):
    current_home: PointInput | None = None
    current_monthly_rent: Nonnegative | None = None
    current_actual_commutes: list[ActualCommute] = Field(default_factory=list, max_length=2)
    no_increase_total_commute: bool = False
    no_increase_each_commute: bool = False
    expected_stay_months: int = Field(default=12, ge=1, le=36)
    costs: MovingCosts | None = None


class OptimizeRequest(ContractModel):
    city: CityId
    mode_type: ModeType
    commute_mode: Literal["metro"]
    workplaces: list[Workplace] = Field(min_length=1, max_length=2)
    layout: Layout
    rental_type: RentalType = "entire"
    price_type: PriceType = "listing"
    max_monthly_rent: Nonnegative
    max_total_commute_minutes: Nonnegative | None = None
    max_home_walk_minutes: float = Field(default=15, ge=10, le=25)
    hypothetical_curve_limit_minutes: Nonnegative | None = None
    moving: MovingInput | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        ids = sorted(work.workplace_id for work in self.workplaces)
        if ids != (["A"] if self.mode_type == "single" else ["A", "B"]):
            raise ValueError("Workplace IDs must match mode_type")
        if self.mode_type == "single" and self.max_total_commute_minutes is not None:
            raise ValueError("Single mode cannot set a total commute limit")
        hypothetical = self.hypothetical_curve_limit_minutes
        if hypothetical is not None and (
            self.mode_type != "single" or hypothetical <= self.workplaces[0].max_commute_minutes
        ):
            raise ValueError("Hypothetical curve requires a wider single-person limit")
        if self.moving:
            actual = [entry.workplace_id for entry in self.moving.current_actual_commutes]
            if len(set(actual)) != len(actual) or set(actual) - set(ids):
                raise ValueError("Actual commute IDs must be unique and match workplaces")
        return self

    @property
    def ordered_workplaces(self) -> list[Workplace]:
        return sorted(self.workplaces, key=lambda work: work.workplace_id)


class DebugCandidate(PointInput):
    id: Name
    name: Name
    district: str = ""
    rent_median: Nonnegative


class DebugOptimizeRequest(OptimizeRequest):
    candidates: list[DebugCandidate] | None = None

    @model_validator(mode="after")
    def validate_candidates(self):
        if self.candidates is not None and len({c.id for c in self.candidates}) != len(self.candidates):
            raise ValueError("Candidate IDs must be unique")
        return self


class EffectiveConstraints(ContractModel):
    max_monthly_rent: Nonnegative
    max_commute_minutes: dict[WorkplaceId, float]
    max_total_commute_minutes: Nonnegative | None
    max_home_walk_minutes: float
    no_increase_total_commute: bool
    no_increase_each_commute: bool


class Issue(ContractModel):
    code: str
    field: str | None = None


class Coverage(ContractModel):
    qualified_communities: int = 0
    covered_stations: int = 0
    eligible_stations: int = 0


class ResultMetadata(ContractModel):
    city: str
    layout: Layout
    rental_type: RentalType
    price_type: PriceType
    release_id: str
    rent_version: str
    metro_version: str | None = None
    fare_version: str | None = None
    access_version: str | None = None
    algorithm_version: str
    observed_from: date | None = None
    observed_to: date | None = None
    published_at: datetime | None = None
    coverage_metro_version: str | None = None
    freshness: Freshness | None = None
    coverage: Coverage = Field(default_factory=Coverage)
    route_strategy: Literal["fastest_valid"] = "fastest_valid"
    optimality_scope: Literal["released_verified_routes", "verified_subset", "demo_subset"]
    eligible_count: int = 0
    safely_excluded_count: int = 0
    evaluated_count: int = 0
    unreachable_count: int = 0
    feasible_count: int = 0
    routing_failed_count: int = 0
    unverified_direct_walk_count: int = 0
    fare_complete_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class CommunityResult(ContractModel):
    id: str
    name: str
    district: str
    point: DisplayPoint
    rent_median: Nonnegative
    rent_p25: Nonnegative | None
    rent_p75: Nonnegative | None
    independent_sample_count: int
    observed_from: date | None
    observed_to: date | None
    confidence: Literal["qualified", "debug", "reference", "low_sample"]


class CommuteDetail(ContractModel):
    workplace_id: WorkplaceId
    route_id: str
    mode: Literal["metro", "direct_walk"]
    one_way_minutes: Nonnegative
    home_walk_minutes: Nonnegative
    work_walk_minutes: Nonnegative
    one_way_fare: Nonnegative | None
    monthly_fare: Nonnegative | None
    estimate_status: Literal["static_estimate", "verified"]
    fare_status: Literal["verified", "official_rule", "unknown", "estimated"]
    fare_order_verified: bool
    board_station_id: str | None
    alight_station_id: str | None


class TheoreticalRent(ContractModel):
    kind: Literal["workplace_area", "geometric_midpoint_area"]
    radius_km: Literal[1, 3]
    qualified_communities: int
    independent_sample_count: int
    observed_from: date | None
    observed_to: date | None
    rent_median: Nonnegative
    layout: Layout
    rental_type: RentalType
    price_type: PriceType


class CurrentCommute(ActualCommute):
    time_source: Literal["user_actual", "model_estimated"] | None = None
    fare_source: Literal["user_actual", "model_estimated"] | None = None


class CurrentBaseline(ContractModel):
    monthly_rent: Nonnegative | None = None
    commutes: list[CurrentCommute] = Field(default_factory=list)


class Baseline(ContractModel):
    theoretical_rent: TheoreticalRent | None = None
    current_home: CurrentBaseline | None = None


class Comparison(ContractModel):
    theoretical_rent_difference: float | None = None
    actual_rent_difference: float | None = None
    commute_changes_by_workplace: dict[WorkplaceId, float | None] = Field(default_factory=dict)
    monthly_cash_net_saving: float | None = None
    one_time_nonrefundable_cost: Nonnegative | None = None
    refundable_deposit: Nonnegative | None = None
    payback_months: Nonnegative | None = None
    horizon_net_cash_gain: float | None = None
    payback_status: Literal["insufficient_cost_data", "not_recoverable", "recoverable"] | None = None


class Scheme(ContractModel):
    community: CommunityResult
    commute_by_workplace: list[CommuteDetail]
    total_commute_minutes: Nonnegative
    commute_gap_minutes: Nonnegative | None
    monthly_cash_cost: Nonnegative | None
    monthly_time_cost: Nonnegative
    generalized_monthly_cost: Nonnegative | None
    comparison: Comparison


class Schemes(ContractModel):
    lowest_rent: Scheme | None = None
    shortest_commute: Scheme | None = None
    most_balanced: Scheme | None = None
    best_value: Scheme | None = None


class ParetoResult(ContractModel):
    objectives: list[str] = Field(default_factory=list)
    items: list[Scheme] = Field(default_factory=list, max_length=20)
    total_nondominated: int = 0
    truncated: bool = False
    fare_complete_count: int = 0
    scope: Literal["fee_complete_subset", "complete_feasible_set"] = "fee_complete_subset"


class CurveStep(ContractModel):
    threshold_minutes: Nonnegative
    min_rent: Nonnegative | None
    community_id: str | None


class TimeRentCurve(ContractModel):
    kind: Literal["current", "hypothetical"]
    limit_minutes: Nonnegative
    steps: list[CurveStep]


class ConstraintChange(ContractModel):
    field: Literal["budget", "person_time", "total_time", "home_walk"]
    workplace_id: WorkplaceId | None = None
    old_value: Nonnegative
    new_value: Nonnegative


class Diagnostic(ContractModel):
    changes: list[ConstraintChange]
    verified: bool
    newly_feasible_count: int
    recomputed_scope: str


class Diagnostics(ContractModel):
    single_dimension_unlocks: bool
    alternatives: list[Diagnostic] = Field(default_factory=list)


class OptimizeResponse(ContractModel):
    status: OptimizeStatus
    reason_code: str | None = None
    issues: list[Issue] = Field(default_factory=list)
    effective_constraints: EffectiveConstraints | None = None
    metadata: ResultMetadata | None = None
    baseline: Baseline = Field(default_factory=Baseline)
    schemes: Schemes = Field(default_factory=Schemes)
    pareto: ParetoResult = Field(default_factory=ParetoResult)
    time_rent_curve: TimeRentCurve | None = None
    hypothetical_time_rent_curve: TimeRentCurve | None = None
    diagnostics: Diagnostics | None = None
    feasible_h3_cells: list[str] = Field(default_factory=list)
