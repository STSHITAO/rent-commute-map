"""Offline validation of WP4 performance measurements and release provenance."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


TARGETS_MS = {"couple": 1500, "static_hit": 300, "heatmap": 1000}
WORKLOADS = ("single", "couple", "static_hit", "heatmap")
EXTENDED = ("no_feasible", "places", "community", "route")
OPTIMIZATIONS = {"single", "couple", "no_feasible"}
ROUTE_COUNTS = (
    "eligible_count", "safely_excluded_count", "evaluated_count", "routing_failed_count",
    "unreachable_count", "feasible_count", "unverified_direct_walk_count", "fare_complete_count",
)


class ReportModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ReleaseEvidence(ReportModel):
    release_id: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    city: str = Field(min_length=1)
    layout: Literal["1br", "2br", "3br"]
    algorithm_version: str = Field(min_length=1)
    rent_version: str = Field(min_length=1)
    metro_version: str = Field(min_length=1)
    fare_version: str = Field(min_length=1)
    access_version: str = Field(min_length=1)
    places_version: str = Field(min_length=1)
    observed_from: date
    observed_to: date
    published_at: datetime
    freshness: Literal["current", "warning", "stale"]
    coverage_metro_version: str = Field(min_length=1)
    approved_source_ids: list[str] = Field(min_length=1)
    qualified_communities: int = Field(gt=0)
    covered_stations: int = Field(ge=0)
    eligible_stations: int = Field(gt=0)
    release_guard_passed: bool
    publication_verified: bool
    fixture: bool
    unit_accepted: bool
    publicly_open: bool


class Machine(ReportModel):
    platform: str = Field(min_length=1)
    cpu_model: str = Field(min_length=1)
    logical_cpus: int = Field(gt=0)
    effective_cpus: float = Field(gt=0)
    memory_mb: float = Field(gt=0)
    target: Literal["2C4G"]
    matches_target: bool


class Measurement(ReportModel):
    workload: Literal["single", "couple", "static_hit", "heatmap", "no_feasible", "places", "community", "route"]
    process_cpu_percent: float | None = Field(default=None, ge=0)
    concurrency: int = Field(gt=0)
    samples: int = Field(gt=0)
    p50_ms: float = Field(ge=0)
    p95_ms: float = Field(ge=0)
    p99_ms: float = Field(ge=0)
    status_counts: dict[str, int]
    failure_counts: dict[str, int]
    routing_counts: dict[str, int]
    cache_hits: int = Field(ge=0)


class PerformanceReport(ReportModel):
    schema_version: Literal[1]
    measured_at: datetime
    measurement_layer: Literal["in_process_asgi"]
    cache_layer: Literal["version_pinned_public_http_response"]
    python: str = Field(min_length=1)
    dependencies: dict[str, str]
    release: ReleaseEvidence
    machine: Machine
    matrix_stations: int = Field(gt=0)
    matrix_states: int = Field(gt=0)
    peak_rss_mb: float = Field(gt=0)
    distinct_detail_routes: int | None = Field(default=None, ge=1)
    query_seed: int
    measurements: list[Measurement] = Field(min_length=1)


def matches_target(cpus, memory_mb):
    return cpus == 2 and 3584 <= memory_mb <= 4352


def _demo_marker(value):
    if isinstance(value, str):
        return "benchmark_seed" in value.casefold()
    if isinstance(value, dict):
        return any(_demo_marker(item) for pair in value.items() for item in pair)
    return isinstance(value, (list, tuple)) and any(_demo_marker(item) for item in value)


def validate_report(document, *, expected_release=None, candidate=False):
    """Return machine-readable reasons, including when a valid diagnostic run cannot qualify."""
    errors = []
    if _demo_marker(document):
        errors.append("BENCHMARK_SEED")
    try:
        report = PerformanceReport.model_validate_json(json.dumps(document, allow_nan=False))
    except (ValidationError, TypeError, ValueError):
        return [*errors, "INVALID_REPORT_SCHEMA"]
    release = report.release
    if (
        report.measured_at.utcoffset() is None or release.published_at.utcoffset() is None
        or not release.observed_from <= release.observed_to <= release.published_at.date() + timedelta(days=1)
    ):
        errors.append("INVALID_RELEASE_DATES")
    if (
        release.fixture or not release.release_guard_passed or release.publication_verified == candidate
        or not release.unit_accepted or not release.publicly_open
        or release.freshness == "stale" or (not candidate and release.coverage_metro_version != release.metro_version)
        or release.covered_stations > release.eligible_stations or release.eligible_stations > report.matrix_stations
        or report.matrix_states < report.matrix_stations
        or any(not value.strip() for value in release.approved_source_ids)
    ):
        errors.append("RELEASE_NOT_ACCEPTED")
    if expected_release is not None:
        try:
            expected = ReleaseEvidence.model_validate_json(json.dumps(expected_release, allow_nan=False))
        except (ValidationError, ValueError, TypeError):
            expected = None
        if release != expected:
            errors.append("PINNED_RELEASE_MISMATCH")
    if not report.machine.matches_target or not matches_target(report.machine.effective_cpus, report.machine.memory_mb):
        errors.append("MACHINE_NOT_2C4G")
    if (not {"fastapi", "pydantic", "numpy", "h3", "httpx"} <= report.dependencies.keys()
            or any(not value.strip() for value in report.dependencies.values())):
        errors.append("MISSING_DEPENDENCY_VERSIONS")
    groups = set()
    extended = candidate or any(row.workload in EXTENDED for row in report.measurements)
    if extended and not report.distinct_detail_routes:
        errors.append("NO_DETAIL_ROUTES")
    for row in report.measurements:
        key = row.workload, row.concurrency
        label = f"{row.workload}@{row.concurrency}"
        if key in groups:
            errors.append(f"DUPLICATE_MEASUREMENT:{label}")
        groups.add(key)
        if row.samples < 200:
            errors.append(f"INSUFFICIENT_SAMPLES:{label}")
        if not row.p50_ms <= row.p95_ms <= row.p99_ms:
            errors.append(f"INVALID_PERCENTILES:{label}")
        counts = row.status_counts
        allowed = {"OK", "NO_FEASIBLE"} if row.workload in OPTIMIZATIONS else {"HTTP_200"}
        if candidate and row.workload in {"single", "couple"} and (
                not counts.get("OK") or row.routing_counts.get("feasible_count", 0) <= 0):
            errors.append(f"NO_SUCCESSFUL_OPTIMIZATION:{label}")
        if row.workload == "no_feasible":
            allowed = {"NO_FEASIBLE"}
        if extended and row.process_cpu_percent is None:
            errors.append(f"MISSING_CPU_USAGE:{label}")
        if any(value < 0 for value in counts.values()) or sum(counts.values()) != row.samples:
            errors.append(f"INVALID_STATUS_COUNTS:{label}")
        if set(counts) - allowed or any(row.failure_counts.values()):
            errors.append(f"REQUEST_FAILURES:{label}")
        if row.workload == "static_hit" and row.cache_hits != row.samples:
            errors.append(f"STATIC_CACHE_MISS:{label}")
        if row.workload != "static_hit" and row.cache_hits:
            errors.append(f"UNEXPECTED_RESPONSE_CACHE:{label}")
        if row.workload in OPTIMIZATIONS:
            routing = row.routing_counts
            if (
                set(routing) != set(ROUTE_COUNTS) or any(value < 0 for value in routing.values())
                or routing.get("eligible_count") != row.samples * release.qualified_communities
                or (routing.get("evaluated_count", 0) + routing.get("safely_excluded_count", 0)
                    != routing.get("eligible_count")) or routing.get("routing_failed_count", 0) != 0
            ):
                errors.append(f"INVALID_ROUTING_COVERAGE:{label}")
        if row.workload in TARGETS_MS and row.p95_ms > TARGETS_MS[row.workload]:
            errors.append(f"P95_EXCEEDS_TARGET:{label}")
    levels = {level for _, level in groups} | {1, 5}
    required = WORKLOADS + EXTENDED if extended else WORKLOADS
    if groups != {(kind, level) for kind in required for level in levels}:
        errors.append("MISSING_WORKLOAD_OR_CONCURRENCY")
    return errors


def verify_report_file(path: Path, *, expected_release=None, candidate=False):
    with path.open(encoding="utf-8-sig") as source:
        return validate_report(json.load(source), expected_release=expected_release, candidate=candidate)
