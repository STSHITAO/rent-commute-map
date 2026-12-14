"""Structured, non-personal listing fields shared by list adapters and offline imports."""

import re
from typing import Literal

from pydantic import Field, field_validator

from backend.app.db.rent_contract import Identifier, ListingStatus, Name, StrictModel
from backend.app.services.geo import CoordType


def public_identifier(value):
    compact = re.sub(r"[\s_().（）:\-]+", "", value)
    if re.search(r"(?<!\d)(?:86)?1[3-9]\d{9}(?!\d)|(?<!\d)0\d{9,11}(?!\d)", compact):
        raise ValueError("POSSIBLE_PHONE_NUMBER")
    return value


class Card(StrictModel):
    source_listing_id: Identifier
    community_name: Name
    district: Name
    layout: str = Field(pattern=r"^[1-9]\d*br$")
    rental_type: Literal["entire", "shared", "serviced_apartment"]
    price_type: Literal["listing", "transaction"]
    monthly_rent: float | None = None
    area_sqm: float | None = None
    _listing = field_validator("source_listing_id")(public_identifier)
    listing_status: ListingStatus
    # Optional public community point, never the tenant's exact location.
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    coord_type: CoordType | None = None

    @field_validator("community_name", "district")
    @classmethod
    def safe_label(cls, value):
        if not re.fullmatch(r"[\w·()（）\- ]+", value) or re.search(r"\d{7}|微信|电话|联系", value):
            raise ValueError("EXPECTED_PUBLIC_LABEL")
        return public_identifier(value)
