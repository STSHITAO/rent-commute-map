from copy import deepcopy

import pytest

from backend.app.services.perf_report import validate_report
from backend.scripts.benchmark_performance import benchmark, summarize
from backend.scripts.release_audit import open_release
from backend.tests.wp1_fixtures import CITY, NOW


@pytest.fixture
def measured(accepted_release):
    audit = open_release(accepted_release.releases, "r1", accepted_release.cities, accepted_release.sources, now=NOW)
    return benchmark(audit, accepted_release.cities, CITY, "2br", count=2)


def test_full_http_measurement_runs_on_immutable_fixture(measured):
    assert measured["release"]["release_id"] == "r1"
    assert measured["release"]["fixture"] and measured["release"]["release_guard_passed"]
    assert measured["release"]["publication_verified"]
    assert measured["matrix_stations"] == 4
    assert measured["peak_rss_mb"] > 0
    assert len(measured["measurements"]) == 8
    for row in measured["measurements"]:
        assert row["samples"] == 2 and row["p99_ms"] >= row["p95_ms"] >= row["p50_ms"] >= 0
        assert not row["failure_counts"]
        if row["workload"] == "static_hit":
            assert row["status_counts"] == {"HTTP_200": 2}
            assert row["cache_hits"] == 2
        if row["workload"] in {"single", "couple"}:
            assert row["routing_counts"]["eligible_count"] == 400
    reasons = validate_report(measured)
    assert "RELEASE_NOT_ACCEPTED" in reasons and any(reason.startswith("INSUFFICIENT_SAMPLES") for reason in reasons)
    assert "P95 ms" in summarize(measured, reasons)


@pytest.fixture
def acceptance_contract(measured):
    # Schema/threshold fixture only. The actual measured release above retains its non-production marker.
    report = deepcopy(measured)
    report["release"]["fixture"] = False
    report["machine"].update(logical_cpus=2, effective_cpus=2, memory_mb=4096, matches_target=True)
    for row in report["measurements"]:
        row.update(samples=200, p50_ms=1, p95_ms=2, p99_ms=3,
                   cache_hits=100 * row["cache_hits"])
        row["status_counts"] = {key: count * 100 for key, count in row["status_counts"].items()}
        row["routing_counts"] = {key: count * 100 for key, count in row["routing_counts"].items()}
    return report


def test_complete_provenance_and_boundary_latency_allowed(acceptance_contract):
    bounds = {"couple": 1500, "static_hit": 300, "heatmap": 1000}
    for row in acceptance_contract["measurements"]:
        if row["workload"] in bounds:
            row["p95_ms"] = row["p99_ms"] = bounds[row["workload"]]
    assert validate_report(acceptance_contract, expected_release=acceptance_contract["release"]) == []


@pytest.mark.parametrize("workload,threshold", [("couple", 1500), ("static_hit", 300), ("heatmap", 1000)])
def test_p95_exceeding_any_required_threshold_blocks(acceptance_contract, workload, threshold):
    row = next(row for row in acceptance_contract["measurements"] if row["workload"] == workload)
    row["p95_ms"] = row["p99_ms"] = threshold + .01
    assert validate_report(acceptance_contract) == [f"P95_EXCEEDS_TARGET:{workload}@1"]


def test_report_rejects_marker_missing_fields_or_unpublished_release(acceptance_contract):
    report = deepcopy(acceptance_contract)
    report["release"]["approved_source_ids"].append("benchmark_seed")
    assert "BENCHMARK_SEED" in validate_report(report)
    report = deepcopy(acceptance_contract)
    report["release"]["publication_verified"] = False
    assert "RELEASE_NOT_ACCEPTED" in validate_report(report)
    report = deepcopy(acceptance_contract)
    del report["peak_rss_mb"]
    assert "INVALID_REPORT_SCHEMA" in validate_report(report)
