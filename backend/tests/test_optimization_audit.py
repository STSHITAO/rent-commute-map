import pytest

from backend.scripts.audit_optimization import measure
from backend.scripts.release_audit import open_release
from backend.tests.wp1_fixtures import CITY, NOW
from backend.tests.wp4a_fixtures import case, release_with_fares


def _measure(release, key):
    audited = open_release(release.releases, key, release.cities, release.sources, now=NOW)
    cases = [case(), case("two", mode="couple"), case("empty", budget=0)]
    result = measure(audited, release.cities[CITY], "2br", cases)
    assert not result["passed"] and result["fixture"]
    assert result["oracle_matches"] == result["query_count"] == 3
    assert result["feasible_queries"] == 2 and result["feasible_routes"] > 0
    return result


def test_unknown_fare_blocks_best_value_not_other_choices(accepted_release):
    result = _measure(accepted_release, "r1")
    assert result["known_pairs"] == result["best_value_count"] == 0
    assert result["missing_fare_rate"] == pytest.approx(2 / 3)
    assert result["route_coverage"] == 0


def test_pair_coverage_deduplicates_directions_without_losing_no_solution_queries(
    tmp_path, raw_store, transport
):
    release = release_with_fares(tmp_path, raw_store, transport)
    result = _measure(release, "case-fixture")
    assert result["known_pairs"] == result["directed_pairs"] == 12
    assert result["best_value_rate"] == pytest.approx(2 / 3)
    assert result["route_coverage"] == 1
