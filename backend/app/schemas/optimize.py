"""Data contracts for the offline rent and commute optimizer."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Nonnegative = Annotated[float, Field(ge=0)]
Latitude = Annotated[float, Field(ge=-90, le=90, description="WGS-84 latitude in degrees")]
Longitude = Annotated[
    float, Field(ge=-180, le=180, description="WGS-84 longitude in degrees")
]


class ContractModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class WGS84Location(ContractModel):
    latitude: Latitude
    longitude: Longitude


class CommuteMode(StrEnum):
    METRO = "metro"
    DRIVING = "driving"
    CYCLING = "cycling"
    WALKING = "walking"


class Workplace(WGS84Location):
    name: Name
    mode: CommuteMode = Field(strict=False)
    max_commute_minutes: Nonnegative
    time_value_yuan_per_hour: Nonnegative


class OptimizeRequest(ContractModel):
    workplaces: list[Workplace] = Field(min_length=1)
    max_total_commute_minutes: Nonnegative
    max_monthly_rent: Nonnegative
    layout: Name = Field(description="Exact layout label, for example 一居, 两居, or 三居")


class Community(WGS84Location):
    id: Name
    name: Name
    layout: Name
    monthly_rent: Nonnegative


class CommuteDetail(ContractModel):
    workplace: Workplace
    commute_minutes: Nonnegative


class Recommendation(ContractModel):
    community: Community
    commutes: list[CommuteDetail] = Field(min_length=1)
    total_commute_minutes: Nonnegative
    max_commute_diff_minutes: Nonnegative
    monthly_fare: Nonnegative
    generalized_monthly_cost: Nonnegative
    monthly_rent_savings: float | None = Field(
        description="Baseline rent minus this rent in yuan, or null without a baseline"
    )


class OptimizeResponse(ContractModel):
    baseline_monthly_rent: Nonnegative | None = Field(
        description="Median same-layout rent near the WGS-84 workplace midpoint (1 km, then 3 km, then five nearest offers)"
    )
    lowest_rent: Recommendation | None = None
    shortest_commute: Recommendation | None = None
    most_balanced: Recommendation | None = None
    best_value: Recommendation | None = None
