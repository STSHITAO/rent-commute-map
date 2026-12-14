"""Strict local registry for rental sources and production-use authorization."""

from collections.abc import Iterator, Mapping
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..services.geo import CoordType
from .city_config import _UniqueLoader


DEFAULT_SOURCE_REGISTRY = Path(__file__).resolve().parents[3] / "config" / "data_sources.yaml"
SourceId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Purpose = Literal["local_observation", "production_aggregation", "validation"]


class SourceRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    source_id: SourceId
    provider: Text
    source_family: SourceId | None = None
    acquisition_url: Annotated[str, Field(pattern=r"^https://[^\s]+$")] | None
    license_or_authorization: Text
    approval_status: Literal["approved", "pending", "rejected"]
    verified_on: date | None
    allowed_purposes: list[Purpose]
    attribution: Text | None
    default_coord_type: CoordType | None

    @property
    def family(self):
        if self.source_id in {"lianjia", "beike", "ke"}:
            return "beike"
        if self.source_id in {"anjuke", "58", "wuba", "ganji", "city58"}:
            return "group58"
        return self.source_family or self.source_id

    @field_validator("verified_on", mode="before")
    @classmethod
    def parse_date(cls, value):
        if isinstance(value, str):
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError("Expected a YYYY-MM-DD verification date")
            return day
        return value

    @model_validator(mode="after")
    def check_authorization(self):
        if len(set(self.allowed_purposes)) != len(self.allowed_purposes):
            raise ValueError("Duplicate permitted purpose")
        if self.approval_status == "approved" and (self.verified_on is None or not self.allowed_purposes):
            raise ValueError("Approved sources need a verification date and permitted purposes")
        if self.source_id == "benchmark_seed" and self.approval_status == "approved":
            raise ValueError("Benchmark seeds cannot be approved")
        return self


class _RegistryDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    schema_version: Literal[1]
    sources: list[SourceRecord]


class SourceRegistry(Mapping[str, SourceRecord]):
    def __init__(self, records):
        records = tuple(records)
        self._sources = MappingProxyType({row.source_id: row for row in records})
        if len(self._sources) != len(records):
            raise ValueError("Duplicate source_id")

    def __getitem__(self, key: str) -> SourceRecord:
        return self._sources[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._sources)

    def __len__(self) -> int:
        return len(self._sources)

    @classmethod
    def load(cls, path: Path = DEFAULT_SOURCE_REGISTRY):
        data = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_UniqueLoader)
        return cls(_RegistryDocument.model_validate(data).sources)

    def require_local(self, source_id: str, on_date: date) -> SourceRecord:
        """Registered public lists may be sampled locally without qualifying for release."""
        row = self.get(source_id)
        if (row and row.approval_status == "pending" and row.acquisition_url
                and row.allowed_purposes == ["local_observation"] and row.source_id != "benchmark_seed"):
            return row
        return self.require(source_id, "local_observation", on_date)

    def require(self, source_id: str, purpose: Purpose, on_date: date) -> SourceRecord:
        row = self.get(source_id)
        if (
            not row or row.approval_status != "approved" or purpose not in row.allowed_purposes
            or row.verified_on is None or row.verified_on > on_date
        ):
            raise ValueError("SOURCE_NOT_APPROVED")
        return row
