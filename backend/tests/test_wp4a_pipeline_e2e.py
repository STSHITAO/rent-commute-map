import csv

from backend.app.db import raw_store as raw_module
from backend.app.db.release_files import atomic_json
from backend.app.db.release_reader import LocalReleaseSource
from backend.scripts import (
    benchmark_performance, build_fare_matrix, build_metro_graph, etl_rent_data, export_case_report,
    extract_metro_evidence_draft, import_fare_evidence, publish_release, release_audit, validate_metro_truth,
)
from backend.tests.wp1_fixtures import CITY, batch, catalog, encode, holdouts, observation, plan, supply_fixture_review
from backend.tests.wp2_fixtures import point
from backend.tests.wp4a_fixtures import FixtureClock, case, cli_config, invoke, write_tiny_pbf


def test_complete_offline_cli_pipeline_in_disposable_directory(tmp_path, raw_store, monkeypatch):
    supply_fixture_review(monkeypatch)
    for module in (raw_module, publish_release, release_audit):
        monkeypatch.setattr(module, "datetime", FixtureClock)
    config_dir, sources = cli_config(tmp_path, raw_store)
    config = raw_store.cities[CITY]
    workspace = tmp_path / "transport"
    workspace.mkdir()
    pbf = workspace / "tiny.osm.pbf"
    write_tiny_pbf(pbf, config)
    catalog_path = tmp_path / "catalog.json"
    atomic_json(catalog_path, [catalog(i) for i in range(200)])
    etl = ["--raw-db", raw_store.path, "--config-dir", config_dir, "--sources", sources]
    assert invoke(monkeypatch, etl_rent_data, *etl, "import-catalog", "--city", CITY, "--input", catalog_path) == 0
    catalog_for_graph = workspace / "catalog.json"
    assert invoke(monkeypatch, etl_rent_data, *etl, "export-transport-catalog", "--city", CITY,
                  "--catalog-version", "catalog1", "--output", catalog_for_graph) == 0

    shared = ["--city", CITY, "--config-dir", config_dir]
    draft, review = workspace / "draft.json", workspace / "review.md"
    assert invoke(monkeypatch, extract_metro_evidence_draft, "draft", *shared, "--input", pbf,
                  "--output", draft, "--review", review) == 0
    document = build_metro_graph.read_json(draft)
    for row in [*document["station_groups"], *document["transfers"]]:
        row["enabled"] = False
    for row in document["fare_scopes"].values():
        row.update(needs_review=False, evidence_id="fixture-reviewed-scope", fare_scope_id="test_scope")
    atomic_json(draft, document)
    evidence_path = workspace / config.metro_build.transfer_evidence
    assert invoke(monkeypatch, extract_metro_evidence_draft, "finalize", *shared, "--input", draft,
                  "--output", evidence_path) == 0
    assert invoke(monkeypatch, build_metro_graph, *shared, "--version", "metro-fixture", "--input", pbf,
                  "--evidence-dir", workspace, "--catalog", catalog_for_graph, "--walk-model-version", "walk1",
                  "--access-version", "access1", "--output-dir", workspace) is None

    metro = workspace / f"metro_{CITY}.json"
    fares_input, fares_evidence, fares = (workspace / name for name in ("fares-input.json", "fare-evidence.json", "fare.json"))
    atomic_json(fares_input, [
        {"board_station_id": key, "alight_station_name": "终点", "fare_scope_id": "test_scope",
         "fare_yuan": "3.50", "evidence_id": "fixture-fares", "evidence_type": "operator_station_pair"}
        for key in ("n:1", "n:2", "n:3")
    ])
    assert invoke(monkeypatch, import_fare_evidence, "import", "--input", fares_input, "--metro", metro,
                  "--output", fares_evidence, "--unmatched", workspace / "unmatched.json", "--symmetric") == 0
    assert invoke(monkeypatch, build_fare_matrix, *shared, "--version", "fare1", "--metro", metro,
                  "--evidence", fares_evidence, "--output", fares) is None
    truth = workspace / "truth.csv"
    truth.write_text("case_id,source_id,home_lat,home_lng,workplace_lat,workplace_lng,observed_minutes\n" + "".join(
        f"fixture-{index},fixture-truth,{point().lat},{point(index/1000).lng},{point(9).lat},{point(9).lng},16\n"
        for index in range(100)
    ), encoding="utf-8")
    assert invoke(monkeypatch, validate_metro_truth, *shared, "--metro", metro, "--truth", truth,
                  "--truth-version", "fixture-truth", "--report", workspace / "truth-report.json") == 0
    assert build_metro_graph.read_json(workspace / "truth-report.json")["passed"]

    transport = workspace / "traffic.json"
    atomic_json(transport, {CITY: {
        "metro_path": metro.name, "metro_version": "metro-fixture", "fare_path": fares.name, "fare_version": "fare1",
        "access_path": f"access_{CITY}.json", "access_version": "access1", "places_path": f"places_{CITY}.json",
        "places_version": "metro-fixture",
    }})
    samples_path, batch_path = tmp_path / "observations.jsonl", tmp_path / "batch.json"
    samples_path.write_bytes(encode([observation(f"fixture-{community}-{listing}", community)
                                    for community in range(200) for listing in range(15)]))
    atomic_json(batch_path, batch("wp4-fixture").model_dump(mode="json"))
    assert invoke(monkeypatch, etl_rent_data, *etl, "import-batch", "--batch", batch_path, "--input", samples_path) == 0
    units, holdout_file = (tmp_path / item for item in ("units.json", "holdouts.csv"))
    atomic_json(units, [plan("wp4-fixture").model_dump(mode="json")])
    with holdout_file.open("w", encoding="utf-8", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=import_fare_evidence.HOLDOUT_FIELDS)
        writer.writeheader()
        writer.writerows(item.model_dump(mode="json") for item in holdouts())

    publication_root = tmp_path / "fixture-publication"
    publish_args = ["--root", publication_root, *etl]
    reviewed = ["--plans", units, "--holdouts", holdout_file, "--traffic", transport]
    assert invoke(monkeypatch, publish_release, *publish_args, "assess", *reviewed, "--report", tmp_path / "quality.json") == 0
    release_id = "wp4a-fixture"
    assert invoke(monkeypatch, publish_release, *publish_args, "publish", *reviewed, "--release-id", release_id,
                  "--algorithm-version", "wp4a") == 0
    args = ["--releases-dir", publication_root / "releases", "--config-dir", config_dir, "--sources", sources, "--release-id", release_id]
    report = tmp_path / "benchmark.json"
    assert invoke(monkeypatch, benchmark_performance, "run", *args, "--city", CITY, "--layout", "2br",
                  "--queries", 2, "--concurrency", 1, "--fixture", "--report", report,
                  "--markdown", tmp_path / "benchmark.md") == 0
    assert build_metro_graph.read_json(report)["release"]["release_id"] == release_id
    cases = tmp_path / "cases.json"
    atomic_json(cases, [case("offline")])
    assert invoke(monkeypatch, export_case_report, *args, "--cases", cases, "--output-dir", tmp_path / "cases") == 0
    assert "非生产验收快照" in (tmp_path / "cases" / "offline.html").read_text(encoding="utf-8")
    assert invoke(monkeypatch, publish_release, *publish_args, "publish", "--release-id", "wp4a-repack",
                  "--algorithm-version", "wp4a.2") == 0
    assert invoke(monkeypatch, publish_release, *publish_args, "rollback", "--release-id", release_id) == 0
    snapshot = LocalReleaseSource(publication_root).pin()
    assert snapshot.release_id == release_id and snapshot.units[0].rent_version == "r2"
