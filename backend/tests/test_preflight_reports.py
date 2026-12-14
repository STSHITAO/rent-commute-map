"""Synthetic schema boundaries only. No release is built or activated by these tests."""

import pytest

from backend.app.db.production_preflight import digest, review, unit_name, validate_unit
from backend.app.db.release_files import atomic_json, checksum
from backend.app.services.perf_report import ROUTE_COUNTS, verify_report_file
from backend.tests.wp1_fixtures import CITY, END, START


def _performance(release):
    rows = []
    for level in (1, 5):
        for kind in (
            "single",
            "couple",
            "static_hit",
            "heatmap",
            "no_feasible",
            "places",
            "community",
            "route",
        ):
            status, counts = "HTTP_200", {}
            if kind in ("single", "couple", "no_feasible"):
                status = "NO_FEASIBLE" if kind == "no_feasible" else "OK"
                counts = dict.fromkeys(ROUTE_COUNTS, 0)
                counts.update(
                    eligible_count=40000, evaluated_count=40000, feasible_count=200 if status == "OK" else 0
                )
            rows.append(
                dict(
                    workload=kind,
                    concurrency=level,
                    samples=200,
                    p50_ms=1,
                    p99_ms=1600,
                    p95_ms={"couple": 1500, "static_hit": 300, "heatmap": 1000}.get(kind, 20),
                    status_counts={status: 200},
                    failure_counts={},
                    routing_counts=counts,
                    cache_hits=200 if kind == "static_hit" else 0,
                    process_cpu_percent=50,
                )
            )
    return dict(
        schema_version=1,
        release=release,
        measured_at="2026-12-09T02:00:00Z",
        measurements=rows,
        measurement_layer="in_process_asgi",
        cache_layer="version_pinned_public_http_response",
        python="3.11",
        dependencies=dict.fromkeys(("fastapi", "pydantic", "numpy", "h3", "httpx"), "1"),
        machine=dict(
            platform="local",
            cpu_model="cpu",
            logical_cpus=2,
            effective_cpus=2,
            memory_mb=4096,
            matches_target=True,
            target="2C4G",
        ),
        matrix_stations=10,
        matrix_states=20,
        peak_rss_mb=128,
        distinct_detail_routes=2,
        query_seed=37,
    )


@pytest.fixture
def evidence():
    common = dict(
        city=CITY,
        layout="2br",
        rent_version="r1",
        observed_from=START,
        observed_to=END,
        published_at="2026-12-08T00:00:00Z",
        approved_source_ids=["source_a"],
        coverage_metro_version="m1",
    )
    unit = dict(
        **common,
        rental_type="entire",
        price_type="listing",
        window_from=START,
        window_to=END,
        quality=dict(qualified_communities=200, covered_stations=8, eligible_stations=10),
    )
    versions = dict(metro_version="m1", fare_version="f1", access_version="a1", places_version="p1")
    package = dict(release_id="r", manifest_sha256=digest("manifest"), algorithm_version="alg")
    material = dict(
        observation_days=[START, END],
        batches={
            "batch": dict(
                source_id="source_a", input_sha256=digest("input"), metadata_sha256=digest("metadata")
            )
        },
    )
    bound = dict(
        **package,
        units={unit_name(unit): material},
        traffic={CITY: dict(**versions, metro_path="m", fare_path="f")},
        artifacts={"m": {"sha256": digest("metro")}, "f": {"sha256": digest("fare")}},
    )
    rounds = [
        dict(round_no=i, date=day, declared_pages=2, done_pages=2, complete=True)
        for i, day in enumerate((START, END), 1)
    ]
    reports = dict(
        collection=dict(
            batch_inputs=material["batches"],
            campaign_id="c",
            gaps=[],
            rounds=rounds,
            unreviewed=0,
            entity_audit_passed=True,
            holdout_independence_reviewed=True,
        ),
        compliance=dict(
            review_id="review",
            production_use=True,
            privacy=True,
            attribution=True,
            license=True,
            zero_simulated=True,
            operating_network_verified=True,
        ),
        metro=dict(
            city=CITY,
            metro_version="m1",
            metro_sha256=digest("metro"),
            independence_checked=True,
            truth_sha256=digest("truth"),
            calibration_sha256=digest("calibration"),
            passed=True,
            case_count=100,
            evaluated_count=100,
            unevaluated_case_ids=[],
            mae_minutes=5,
            p90_minutes=10,
        ),
        fare=dict(
            city=CITY,
            fare_version="f1",
            metro_sha256=digest("metro"),
            fare_sha256=digest("fare"),
            passed=True,
            discrepancies=[],
            truth_sha256=digest("fare_truth"),
            independent_pair_count=50,
            matched_count=50,
            input_count=50,
            agreement_rate=1,
        ),
        optimization=dict(
            manifest_sha256=package["manifest_sha256"],
            city=CITY,
            layout="2br",
            passed=True,
            fixture=False,
            single=1,
            couple=1,
            oracle_matches=2,
            oracle_agreement=1,
            query_count=2,
            routing_failure_queries=0,
            feasible_queries=2,
            cases_sha256=digest("cases"),
            unverified_walk_queries=0,
            feasible_routes=4,
            known_route_fares=3,
            known_pairs=50,
            directed_pairs=90,
            directed_pair_coverage=50 / 90,
            route_coverage=0.75,
            best_value_count=1,
            best_value_rate=0.5,
            missing_fare_rate=0.5,
            unverified_tie_rate=0,
            missing_or_tie_rate=0.5,
        ),
        performance=_performance(
            dict(
                **common,
                **versions,
                **package,
                **unit["quality"],
                release_guard_passed=True,
                publication_verified=False,
                fixture=False,
                unit_accepted=True,
                publicly_open=True,
                freshness="current",
            )
        ),
    )
    return unit, material, reports, bound


def test_review_requires_six_unchanged_reports_for_same_binding(tmp_path, evidence):
    unit, _, reports, bound = evidence
    name, manifest = unit_name(unit), {"rent_units": [unit]}
    folder = tmp_path / name
    folder.mkdir(parents=True)
    for key, report in reports.items():
        atomic_json(folder / f"{key}.json", report)
    assert not verify_report_file(folder / "performance.json", candidate=True)
    assert "RELEASE_NOT_ACCEPTED" in verify_report_file(folder / "performance.json")
    hashes = {key: checksum(folder / f"{key}.json") for key in reports}
    approval = dict(binding_sha256=digest(bound), reviewer="qa", reports={name: hashes})
    atomic_json(tmp_path / "approval.json", approval)
    assert review(tmp_path, bound, manifest) == digest(approval)
    with pytest.raises(ValueError, match="PREFLIGHT_BINDING"):
        review(tmp_path, {**bound, "algorithm_version": "other"}, manifest)
    atomic_json(folder / "fare.json", {})
    with pytest.raises(ValueError, match="PREFLIGHT_REPORT_CHECKSUM"):
        review(tmp_path, bound, manifest)
    del hashes["fare"]
    atomic_json(tmp_path / "approval.json", approval)
    with pytest.raises(ValueError, match="PREFLIGHT_REPORT_SET"):
        review(tmp_path, bound, manifest)


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("collection.rounds.1.date", START, "TWO_ROUNDS"),
        ("collection.rounds.1.date", "2026-12-08", "TWO_ROUNDS"),
        ("collection.rounds.1.date", "2026-12-04", "TWO_ROUNDS"),
        ("collection.rounds.0.round_no", True, "TWO_ROUNDS"),
        ("collection.rounds.0.done_pages", 2.0, "TWO_ROUNDS"),
        ("collection.rounds.0.done_pages", 1, "TWO_ROUNDS"),
        ("collection.gaps", ["page2"], "COLLECTION"),
        ("collection.holdout_independence_reviewed", False, "COLLECTION"),
        ("compliance.license", False, "COMPLIANCE"),
        ("metro.truth_sha256", digest("calibration"), "METRO_TRUTH"),
        ("metro.metro_sha256", digest("old"), "METRO_TRUTH"),
        ("metro.truth_sha256", "bad", "METRO_TRUTH"),
        ("metro.mae_minutes", True, "METRO_TRUTH"),
        ("metro.mae_minutes", 5.01, "METRO_TRUTH"),
        ("metro.p90_minutes", 10.01, "METRO_TRUTH"),
        ("metro.evaluated_count", 99, "METRO_TRUTH"),
        ("fare.fare_sha256", digest("old"), "FARE_TRUTH"),
        ("fare.truth_sha256", "F" * 64, "FARE_TRUTH"),
        ("optimization.cases_sha256", "f" * 63, "OPTIMIZATION"),
        ("fare.fare_version", "f0", "FARE_TRUTH"),
        ("fare.independent_pair_count", 49, "FARE_TRUTH"),
        ("fare.agreement_rate", 0.99, "FARE_TRUTH"),
        ("optimization.oracle_matches", 1, "OPTIMIZATION"),
        ("optimization.feasible_queries", 0, "OPTIMIZATION"),
        ("optimization.missing_or_tie_rate", 0, "OPTIMIZATION"),
        ("optimization.route_coverage", 1, "OPTIMIZATION"),
        ("optimization.fixture", True, "OPTIMIZATION"),
        ("performance.measurements.1.p95_ms", 1500.01, "PERFORMANCE"),
        ("performance.machine.effective_cpus", 4, "PERFORMANCE"),
        ("performance.release.coverage_metro_version", "m0", "PERFORMANCE"),
        ("performance.release.published_at", "2026-12-07T20:00:00Z", "PERFORMANCE"),
        ("performance.release.approved_source_ids", ["foreign_source"], "PERFORMANCE"),
        ("performance.release.covered_stations", 9, "PERFORMANCE"),
        ("performance.release.eligible_stations", 9, "PERFORMANCE"),
        ("performance.release.rent_version", "r0", "PERFORMANCE"),
        ("performance.release.layout", "1br", "PERFORMANCE"),
    ],
)
def test_reject_invalid_report(evidence, field, value, reason):
    target = evidence[2]
    *parents, key = field.split(".")
    for part in parents:
        target = target[int(part) if part.isdigit() else part]
    target[key] = value
    with pytest.raises(ValueError, match=f"PREFLIGHT_{reason}"):
        validate_unit(*evidence)


@pytest.mark.parametrize(
    "kind,fields,count,reason",
    [
        ("metro", ["evaluated_count", "case_count"], 99, "METRO_TRUTH"),
        ("fare", ["matched_count", "input_count", "independent_pair_count"], 49, "FARE_TRUTH"),
    ],
)
def test_matching_counts_cannot_pass_below_independent_minimum(evidence, kind, fields, count, reason):
    evidence[2][kind].update(dict.fromkeys(fields, count))
    with pytest.raises(ValueError, match=f"PREFLIGHT_{reason}"):
        validate_unit(*evidence)
