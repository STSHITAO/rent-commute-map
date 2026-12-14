"""Shared local ingestion and quarterly snapshot types."""

import re
from datetime import date, datetime, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..config.city_config import CityConfig, CityId, Layout
from ..config.source_registry import SourceId
from ..schemas.optimize import RentalType, PriceType


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Positive = Annotated[float, Field(gt=0)]
ListingStatus = Literal["active", "inactive", "unknown"]
BatchStatus = Literal["pending", "partial", "complete", "rejected"]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)


def parse_day(value: str | date) -> date:
    if type(value) is date:
        return value
    if not isinstance(value, str):
        raise ValueError("Expected a YYYY-MM-DD date")
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Expected a YYYY-MM-DD date")
    return day


def parse_instant(value: str | datetime) -> datetime:
    if isinstance(value, str):
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value):
            raise ValueError("Expected an RFC 3339 timestamp with offset")
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Expected offset-aware timestamp")
    return value.astimezone(timezone.utc)


def timestamp(value: datetime) -> str:
    return parse_instant(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def local_day(value: datetime, config: CityConfig) -> date:
    return value.astimezone(ZoneInfo(config.timezone)).date()


def quarter(day: date) -> tuple[int, int]:
    return day.year, (day.month - 1) // 3


class SamplingWindow(StrictModel):
    window_from: date
    window_to: date

    _parse_day = field_validator("window_from", "window_to", mode="before")(parse_day)

    @model_validator(mode="after")
    def check_window(self):
        if not 7 <= (self.window_to - self.window_from).days + 1 <= 14:
            raise ValueError("SAMPLING_WINDOW_MUST_BE_7_TO_14_DAYS")
        if quarter(self.window_from) != quarter(self.window_to):
            raise ValueError("SAMPLING_WINDOW_CROSSES_QUARTERS")
        return self

    def contains(self, day: date) -> bool:
        return self.window_from <= day <= self.window_to

    def check_publish_date(self, today: date):
        if self.window_to >= today or quarter(self.window_to) != quarter(today):
            raise ValueError("SAMPLING_WINDOW_MUST_PRECEDE_PUBLICATION_IN_SAME_QUARTER")


class Scope(StrictModel):
    layout: Layout
    rental_type: RentalType
    price_type: PriceType

    @property
    def key(self):
        return self.layout, self.rental_type, self.price_type


class DeclaredScope(Scope):
    district: Name


class CollectionBatch(SamplingWindow):
    batch_id: Identifier
    city: CityId
    source_id: SourceId
    declared_scopes: Annotated[list[DeclaredScope], Field(min_length=1)]
    started_at: datetime
    finished_at: datetime | None = None
    status: BatchStatus
    input_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None

    @field_validator("started_at", "finished_at", mode="before")
    @classmethod
    def parse_dates(cls, value):
        return None if value is None else parse_instant(value)

    @model_validator(mode="after")
    def check_batch(self):
        scopes = [(scope.district, *scope.key) for scope in self.declared_scopes]
        if len(scopes) != len(set(scopes)):
            raise ValueError("Duplicate declared scope")
        if self.status == "complete" and self.finished_at is None:
            raise ValueError("Completed batches need finished_at")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("Batch completion precedes start")
        return self


class UnitPlan(SamplingWindow, Scope):
    city: CityId
    rent_version: Identifier
    batch_ids: Annotated[list[Identifier], Field(min_length=1)]
    review_id: Identifier

    @property
    def unit_key(self):
        return self.city, *self.key

    @model_validator(mode="after")
    def check_plan(self):
        if len(set(self.batch_ids)) != len(self.batch_ids):
            raise ValueError("Duplicate batch in unit review")
        return self
