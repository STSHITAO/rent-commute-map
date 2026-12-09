import pytest

from backend.app.db.quality_gate import ListingIdentity, ListingMatches, MatchEvidence, grade_quality
from backend.app.db.rent_aggregation import prepare_unit
from backend.app.engine.metro_provider import MetroNetwork
from backend.tests.wp1_fixtures import (
    CITY, DISTRICTS, NOW, batch, config, fill_unit, holdouts, ingest, observation, plan,
)


def test_city_threshold_is_separate_from_layout_statistics_and_all_accessible_stations_count(raw_store, transport):
    network = MetroNetwork.load(transport[0] / "metro.json")
    fill_unit(raw_store, "one", "1br", samples_per_home=8)
    fill_unit(raw_store, "two", "2br", samples_per_home=8)
    result = prepare_unit(raw_store, plan("one", "two"), network, holdouts(), ListingMatches(), now=NOW)
    quality = result.manifest["quality"]
    assert quality["accepted"]
    assert (quality["independent_sample_count"], quality["city_independent_sample_count"]) == (1600, 3200)
    assert (quality["qualified_communities"], quality["covered_stations"], quality["eligible_stations"]) == (200, 3, 4)
    assert result.stations[2]["coverage"] == "qualified"
    assert result.stations[3]["coverage"] == "missing" and result.stations[3]["rent_median"] is None


@pytest.mark.parametrize("truth, accepted", [(6250, True), (6251, False)])
def test_measured_mdape_is_inclusive_and_fails_above_20_percent(raw_store, transport, truth, accepted):
    fill_unit(raw_store, "complete", "2br")
    result = prepare_unit(
        raw_store, plan("complete"), MetroNetwork.load(transport[0] / "metro.json"),
        holdouts(rent=truth), ListingMatches(), now=NOW,
    )
    quality = result.manifest["quality"]
    assert quality["holdout_count"] == 100
    assert (quality["rent_mdape"] <= .20) is accepted
    assert quality["accepted"] is accepted


@pytest.mark.parametrize("override, blocker", [
    ({"city_independent_sample_count": 2999}, "CITY_SAMPLE_COUNT"),
    ({"qualified_communities": 199}, "QUALIFIED_COMMUNITIES"),
    ({"covered_stations": 69}, "STATION_COVERAGE"),
    ({"coordinate_match_rate": .899}, "COORDINATE_MATCH_RATE"),
    ({"holdout_count": 99}, "HOLDOUT_COUNT"),
    ({"rent_mdape": None}, "HOLDOUT_MDAPE"),
    ({"complete_districts": DISTRICTS[:1]}, "INCOMPLETE_CITY_SCOPE"),
])
def test_each_quality_threshold_blocks_independently(override, blocker):
    args = {
        "complete_districts": DISTRICTS, "city_independent_sample_count": 3000, "independent_sample_count": 1500,
        "qualified_communities": 200, "covered_stations": 70, "eligible_stations": 100,
        "coordinate_match_rate": .90, "holdout_count": 100, "rent_mdape": .20,
    }
    assert grade_quality(config(), plan("scope"), **args).accepted
    report = grade_quality(config(), plan("scope"), **{**args, **override})
    assert (report.accepted, report.blockers) == (False, (blocker,))


def test_holdout_matching_a_training_listing_across_sources_blocks_report(raw_store, transport):
    ingest(raw_store, batch("active"), [observation("original")])
    evidence = MatchEvidence(evidence_id="same-property", listings=[
        ListingIdentity(source_id="source_a", source_listing_id="original"),
        ListingIdentity(source_id="source_b", source_listing_id="truth-2br-0"),
    ])
    with pytest.raises(ValueError, match="HOLDOUT_OVERLAPS_TRAINING"):
        prepare_unit(raw_store, plan("active"), MetroNetwork.load(transport[0] / "metro.json"), holdouts(),
                     ListingMatches([evidence]), now=NOW)


def test_coordinate_match_rate_includes_valid_scope_unmatched_active_records(raw_store, transport):
    rows = [observation(f"valid-{i}") for i in range(9)]
    rows += [observation("unmatched", community_id="unknown")]
    ingest(raw_store, batch("coordinate"), rows)
    result = prepare_unit(raw_store, plan("coordinate"), MetroNetwork.load(transport[0] / "metro.json"), [],
                          ListingMatches(), now=NOW)
    assert result.manifest["quality"]["coordinate_match_rate"] == .90
    assert (result.rents[0]["confidence"], result.rents[0]["independent_sample_count"]) == ("qualified", 9)
