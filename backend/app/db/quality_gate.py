"""Independent acceptance criteria and contamination checks for quarterly rents."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

import numpy as np
from pydantic import Field, field_validator, model_validator

from ..config.source_registry import SourceId, SourceRegistry
from .rent_contract import Identifier, Positive, Scope, StrictModel, local_day, parse_instant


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
    observed_at: datetime

    _observed = field_validator("observed_at", mode="before")(parse_instant)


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


def verify_holdouts(samples, sources: SourceRegistry, matches: ListingMatches, observed_keys, today, qualified_rents,
                    *, plan, config, training_sources):
    identities = set()
    errors = []
    validation_sources = set()
    families = {sources[key].family for key in training_sources}
    same_pool = set()
    for row in samples:
        sources.require(row.source_id, "validation", today)
        sources.require(row.source_id, "validation", local_day(row.observed_at, config))
        key = matches.key(row.identity)
        if key in observed_keys:
            raise ValueError("HOLDOUT_OVERLAPS_TRAINING")
        if key in identities:
            raise ValueError("HOLDOUT_DUPLICATE_LISTING")
        if not plan.contains(local_day(row.observed_at, config)):
            raise ValueError("HOLDOUT_OUTSIDE_SAMPLING_WINDOW")
        if sources[row.source_id].family in families:
            same_pool.add(row.source_id)
        identities.add(key)
        prediction = qualified_rents.get(row.community_id)
        if prediction is not None:
            delta = abs(prediction - row.monthly_rent) / row.monthly_rent
            if not np.isfinite(delta):
                raise ValueError("NONFINITE_HOLDOUT_ERROR")
            errors.append(delta)
            validation_sources.add(row.source_id)
    if same_pool:
        raise ValueError("HOLDOUT_SHARED_SOURCE_FAMILY")
    return len(errors), float(np.median(errors)) if errors else None, sorted(validation_sources)


def holdout_diagnostics(samples, qualified, districts, near_metro, training_prices):
    """Describe the scored population separately from the listing-level acceptance error."""
    groups = defaultdict(list)
    strata = {key: Counter() for key in ("district", "monthly_yuan", "metro_within_15min")}
    possible_overlap = 0
    for sample in samples:
        key, price = sample.community_id, sample.monthly_rent
        if key not in qualified:
            continue
        groups[key].append(price)
        possible_overlap += (key, price) in training_prices
        strata["district"][districts[key]] += 1
        band = "<2000" if price < 2000 else "2000-3999" if price < 4000 else ">=4000"
        strata["monthly_yuan"][band] += 1
        strata["metro_within_15min"]["yes" if key in near_metro else "no"] += 1
    errors = []
    for key, prices in groups.items():
        if len(prices) >= 3:
            actual = float(np.median(prices))
            errors.append(abs(qualified[key] - actual) / actual)
    return {
        "input_count": len(samples), "scored_count": sum(map(len, groups.values())),
        "scored_communities": len(groups), "same_community_price_review": possible_overlap,
        "strata": {key: dict(value) for key, value in strata.items()},
        "communities_with_three_holdouts": len(errors),
        "community_median_ape": float(np.median(errors)) if errors else None,
    }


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
