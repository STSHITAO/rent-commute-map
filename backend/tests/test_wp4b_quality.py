"""Deterministic acceptance checks only. No live data access."""

from dataclasses import asdict

import pytest

from backend.app.db.quality_gate import HoldoutSample, ListingMatches
from backend.app.db.raw_store import _Catalog
from backend.app.db.rent_aggregation import prepare_unit
from backend.app.db.rent_contract import parse_instant
from backend.app.engine.fare_provider import FareMatrix
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.services.perf_report import validate_report
from backend.scripts.benchmark_performance import benchmark
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.import_fare_evidence import StationResolver, import_evidence, verify_fares
from backend.scripts.release_audit import open_release
from backend.tests.test_evidence_tools import row
from backend.tests.wp1_fixtures import CITY, NOW, batch, catalog, config, holdouts, ingest, observation, plan
from backend.tests.wp2_fixtures import point


def test_name_conflicts_and_pending_homonyms_do_not_become_exact(raw_store):
    raw_store.import_catalog(
        CITY,
        [
            {**catalog(0, name="花园一期"), "aliases": ["花苑一期", "花园二期"]},
            catalog(2, name="北苑"),
            catalog(4, name="北苑", verification="pending"),
            catalog(6, name="花园南区"),
        ],
    )
    with raw_store.read() as db:
        matcher = _Catalog(db, CITY, 200)

        def level(name, **extra):
            return matcher.classify({"community_name": name, "district": "一区", **extra}, point())[0]

        assert level("花园一期") == "L1"
        assert level("花苑一期") == "L2"
        assert level("花园") == "L3"
        assert level("花园二期") == level("花园北区") == "L4"
        assert level("北苑") == "L4"
        assert level("花园二期", community_id="c000") == "L4"
        assert level("花园一期", community_id="c000", district="二区") == "L4"
    rows = [
        observation("one", community_id=None, community_name="花园一期", **asdict(point())),
        observation("two", community_id=None, community_name="北苑"),
        observation("three", community_id=None, community_name="花园", **asdict(point())),
    ]
    assert ingest(raw_store, batch("scope"), rows)["matched"] == 1


@pytest.mark.parametrize(
    "instant,valid",
    [
        ("2026-11-30T15:59:59Z", False),
        ("2026-11-30T16:00:00Z", True),
        ("2026-12-07T15:59:59Z", True),
        ("2026-12-07T16:00:00Z", False),
    ],
)
def test_holdout_uses_local_window_and_sparse_denominator(raw_store, transport, instant, valid):
    inputs = [observation(str(i)) for i in range(6)] + [
        observation("sparse", 2),
        observation("pending", community_id="absent"),
    ]
    ingest(raw_store, batch("a"), inputs)
    samples = [
        sample.model_copy(update={"observed_at": parse_instant(instant), "community_id": "c000"})
        for sample in holdouts(count=3)
    ]
    args = raw_store, plan("a"), MetroNetwork.load(transport[0] / "metro.json"), samples, ListingMatches()
    if not valid:
        with pytest.raises(ValueError, match="HOLDOUT_OUTSIDE_SAMPLING_WINDOW"):
            prepare_unit(*args, now=NOW)
        return
    unit = prepare_unit(*args, now=NOW)
    assert unit.manifest["quality"]["coordinate_match_rate"] == 7 / 8
    assert unit.diagnostics["community_median_ape"] == 0
    assert unit.diagnostics["same_community_price_review"] == 3
    assert unit.diagnostics["scored_count"] == 3


def test_missing_clock_or_sibling_platform_cannot_substitute_for_independent_evidence(raw_store, transport):
    sample = holdouts(count=1)[0]
    with pytest.raises(ValueError):
        HoldoutSample.model_validate(sample.model_dump(exclude={"observed_at"}))
    source = raw_store.sources["source_a"]
    assert (
        source.model_copy(update={"source_id": "beike"}).family
        == source.model_copy(update={"source_id": "lianjia"}).family
    )
    raw_store.sources = type(raw_store.sources)(
        [item.model_copy(update={"source_family": "pool"}) for item in raw_store.sources.values()]
    )
    ingest(raw_store, batch("train"), [observation("one")])
    with pytest.raises(ValueError, match="SHARED_SOURCE_FAMILY"):
        prepare_unit(
            raw_store,
            plan("train"),
            MetroNetwork.load(transport[0] / "metro.json"),
            [sample],
            ListingMatches(),
            now=NOW,
        )


def test_references_cannot_recycle_another_cells_source(transport):
    network = MetroNetwork.load(transport[0] / "metro.json")
    resolver = StationResolver(network.stations)
    a, b = network.stations[:2]
    evidence = [
        row(a.name, b.name, fare_fen=300, evidence="doc-a"),
        row(b.name, a.name, fare_fen=300, evidence="doc-b"),
    ]
    statement, _ = import_evidence(CITY, evidence, resolver)
    matrix = FareMatrix(build_fares(config(), resolver.stations, statement, "v"), CITY, resolver.stations)
    result = verify_fares([{**evidence[0], "evidence_id": "doc-b"}], resolver, matrix)
    assert result["discrepancies"][0]["reason"] == "REFERENCE_REUSES_MATRIX_EVIDENCE"
    assert verify_fares([], resolver, matrix)["agreement_rate"] is None


def test_extended_performance_uses_pinned_http_routes_and_rejects_fixture(accepted_release):
    audit = open_release(
        accepted_release.releases, "r1", accepted_release.cities, accepted_release.sources, now=NOW
    )
    report = benchmark(
        audit, accepted_release.cities, CITY, "2br", count=3, concurrencies=(1,), extended=True
    )
    groups = {m["workload"]: m for m in report["measurements"]}
    assert len(groups) == 8
    assert all(not m["failure_counts"] and m["process_cpu_percent"] >= 0 for m in groups.values())
    assert groups["no_feasible"]["status_counts"] == {"NO_FEASIBLE": 3}
    assert "RELEASE_NOT_ACCEPTED" in validate_report(report, candidate=True)
