"""Independent acceptance criteria and contamination checks for quarterly rents."""

from dataclasses import dataclass

import numpy as np
from pydantic import Field, model_validator

from ..config.source_registry import SourceId, SourceRegistry
from .rent_contract import Identifier, Positive, Scope, StrictModel


class ListingIdentity(StrictModel):
    source_id: SourceId
    source_listing_id: Identifier

    @property
    def identity(self):
        return self.source_id, self.source_listing_id


class MatchEvidence(StrictModel):
    evidence_id: Identifier
    listings: list[ListingIdentity] = Field(min_length=2)

    @model_validator(mode="after")
    def check_links(self):
        if len({row.source_id for row in self.listings}) != len(self.listings):
            raise ValueError("A cross-source listing group can contain only one ID per source")
        return self


class ListingMatches:
    def __init__(self, evidence=()):
        self.groups = {}
        evidence_ids = set()
        for row in evidence:
            if row.evidence_id in evidence_ids or any(item.identity in self.groups for item in row.listings):
                raise ValueError("Overlapping cross-source match evidence")
            evidence_ids.add(row.evidence_id)
            self.groups.update({item.identity: ("matched", row.evidence_id) for item in row.listings})

    def key(self, identity):
        return self.groups.get(identity, ("source", *identity))


class HoldoutSample(ListingIdentity, Scope):
    city: Identifier
    evidence_id: Identifier
    community_id: Identifier
    monthly_rent: Positive


@dataclass(frozen=True, slots=True)
class QualityReport:
    accepted: bool
    independent_sample_count: int
    city_independent_sample_count: int
    qualified_communities: int
    eligible_stations: int
    covered_stations: int
    coordinate_match_rate: float
    holdout_count: int
    rent_mdape: float | None
    blockers: tuple[str, ...]


def verify_holdouts(samples, sources: SourceRegistry, matches: ListingMatches, observed_keys, today, qualified_rents):
    identities = set()
    errors = []
    validation_sources = set()
    for row in samples:
        sources.require(row.source_id, "validation", today)
        key = matches.key(row.identity)
        if key in observed_keys:
            raise ValueError("HOLDOUT_OVERLAPS_TRAINING")
        if key in identities:
            raise ValueError("HOLDOUT_DUPLICATE_LISTING")
        identities.add(key)
        prediction = qualified_rents.get(row.community_id)
        if prediction is not None:
            delta = abs(prediction - row.monthly_rent) / row.monthly_rent
            if not np.isfinite(delta):
                raise ValueError("NONFINITE_HOLDOUT_ERROR")
            errors.append(delta)
            validation_sources.add(row.source_id)
    return len(errors), float(np.median(errors)) if errors else None, sorted(validation_sources)


def grade_quality(
    config, scope, *, complete_districts, independent_sample_count, city_independent_sample_count,
    qualified_communities, eligible_stations, covered_stations, coordinate_match_rate, holdout_count, rent_mdape,
):
    thresholds = config.rent_collection
    checks = {
        "UNVERIFIED_SERVICE_AREA": config.service_area.status == "verified",
        "LAYOUT_NOT_VALIDATED": scope.layout in config.validation_layouts,
        "INCOMPLETE_CITY_SCOPE": bool(thresholds.required_districts)
        and set(thresholds.required_districts) <= set(complete_districts),
        "CITY_SAMPLE_COUNT": city_independent_sample_count >= thresholds.min_city_independent_samples,
        "QUALIFIED_COMMUNITIES": qualified_communities >= thresholds.min_qualified_communities,
        "STATION_COVERAGE": eligible_stations > 0
        and covered_stations / eligible_stations >= thresholds.min_station_coverage,
        "COORDINATE_MATCH_RATE": coordinate_match_rate >= thresholds.min_coordinate_match_rate,
        "HOLDOUT_COUNT": holdout_count >= thresholds.min_holdout_count,
        "HOLDOUT_MDAPE": rent_mdape is not None and rent_mdape <= thresholds.max_rent_mdape,
    }
    blockers = tuple(reason for reason, passed in checks.items() if not passed)
    return QualityReport(
        not blockers, independent_sample_count, city_independent_sample_count, qualified_communities,
        eligible_stations, covered_stations, coordinate_match_rate, holdout_count, rent_mdape, blockers,
    )
