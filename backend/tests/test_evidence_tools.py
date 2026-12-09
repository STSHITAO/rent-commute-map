from dataclasses import asdict

import pytest

from backend.app.engine.fare_provider import FareMatrix
from backend.app.engine.metro_provider import Station
from backend.scripts import etl_rent_data, extract_osm_communities, import_fare_evidence
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.build_metro_graph import build_city, read_json
from backend.scripts.extract_metro_evidence_draft import extract_draft, finalize, review_markdown
from backend.tests.wp1_fixtures import CITY, catalog, config
from backend.tests.wp2_fixtures import point
from backend.tests.wp3_fixtures import pattern, stop_map
from backend.tests.wp4a_fixtures import cli_config, invoke, write_tiny_pbf


def test_catalog_bridge_exports_only_exact_verified_version(raw_store, tmp_path, monkeypatch):
    raw_store.import_catalog(CITY, [catalog(0), catalog(1, verification="pending"), {**catalog(2), "catalog_version": "other"}])
    directory, _ = cli_config(tmp_path, raw_store)
    target = tmp_path / "wp3-catalog.json"
    assert invoke(monkeypatch, etl_rent_data, "--raw-db", raw_store.path, "--config-dir", directory,
                  "export-transport-catalog", "--city", CITY, "--catalog-version", "catalog1", "--output", target) == 0
    assert read_json(target) == {"city": CITY, "catalog_version": "catalog1",
                                 "communities": [{"community_id": "c000", "point": asdict(point())}]}
    with pytest.raises(ValueError, match="No verified"):
        etl_rent_data.export_transport_catalog(raw_store.path, config(), "missing")


def test_draft_excludes_all_far_same_name_pairs_and_requires_review():
    city = config()
    routes = [pattern("10", "1", [1, 2]), pattern("20", "2", [3, 4]), pattern("30", "3", [5, 6])]
    stops = stop_map(point(-2), point(), point(.12), point(2), point(7.63), point(9),
                     names=["甲", "同名", "同名", "乙", "同名", "丙"])
    data = extract_draft(city, routes, stops)
    assert data["station_groups"][0]["stop_ids"] == ["n:2", "n:3"]
    assert {(item["from_stop_id"], item["to_stop_id"]) for item in data["transfers"]} == {("n:2", "n:3")}
    assert {tuple(row["stop_ids"]) for row in data["distant_same_name"]} == {("n:2", "n:5"), ("n:3", "n:5")}
    assert review_markdown(data).index("远距同名站") < review_markdown(data).index("待审核清单")
    with pytest.raises(ValueError, match="finalized"):
        build_city(city, routes, stops, data, "m")
    with pytest.raises(ValueError, match="needs_review"):
        finalize(city, data)
    data["fare_scopes"]["30"]["enabled"] = False
    for row in [*data["station_groups"], *data["transfers"], *data["fare_scopes"].values()]:
        row.update(evidence_id="fixture-facility", needs_review=False, fare_scope_id="test_scope")
    result = finalize(city, data)
    assert result["fare_scopes"] == {"10": "test_scope", "20": "test_scope"}
    assert result["fare_scope_evidence_ids"]["10"] == "fixture-facility"
    assert "needs_review" not in str(result)
    data["transfers"][0]["to_stop_id"] = "n:5"
    with pytest.raises(ValueError, match="distance"):
        finalize(city, data)


def test_small_pbf_communities_are_direct_pending_catalog_array(tmp_path, raw_store):
    file = tmp_path / "tiny.osm.pbf"
    write_tiny_pbf(file, config())
    rows = extract_osm_communities.extract_communities(config(), [file], "catalog1")
    assert [row["community_id"] for row in rows] == ["osm-n-20", "osm-w-90"]
    assert all(row["verification_status"] == "pending" and "OpenStreetMap" in row["coordinate_source"] for row in rows)
    assert {row["district"] for row in rows} == {"一区", "待核验"}
    assert raw_store.import_catalog(CITY, rows) == 2


def row(first, second, *, evidence="fixture-source", **fare):
    return {"board_station_name": first, "alight_station_name": second,
            "fare_scope_id": config().fare.covered_scope_ids[0], "evidence_type": "operator_station_pair",
            "evidence_id": evidence, **fare}


def test_fare_alias_ambiguity_symmetric_and_integer_official_distance():
    stations = [Station("a", "同名", point()), Station("b", "同名", point(1)), Station("c", "终点", point(2))]
    resolver = import_fare_evidence.StationResolver(stations, {"核验北口": "b"})
    data, audit = import_fare_evidence.import_evidence(CITY, [
        row("同名", "终点", fare_fen=500), row("不存在", "终点", fare_fen=300),
        row("核验北口", "终点", fare_yuan="4.05"),
        {**row("同名", "终点", billed_distance_m="4001"), "board_station_id": "a", "evidence_type": "official_billed_distance"},
    ], resolver, symmetric=True)
    assert [entry["reason"] for entry in audit["unmatched"]] == ["AMBIGUOUS_STATION_NAME", "STATION_NOT_FOUND"]
    assert audit["emitted_pair_count"] == 4
    quotes = {(entry["board_station_id"], entry["alight_station_id"]): entry for entry in data["station_pairs"]}
    assert quotes["b", "c"]["fare_fen"] == quotes["c", "b"]["fare_fen"] == 405
    assert quotes["a", "c"]["billed_distance_m"] == quotes["c", "a"]["billed_distance_m"] == 4001
    _, rejected = import_fare_evidence.import_evidence(CITY, [
        row("核验北口", "终点", fare_fen=400), row("终点", "核验北口", fare_yuan="4.001"),
        row("终点", "核验北口", fare_fen=600),
    ], resolver, symmetric=True)
    assert rejected["unmatched_count"] == 3


def test_independent_fifty_pair_matrix_verification(tmp_path):
    station_ids = [str(i) for i in range(8)]
    resolver = import_fare_evidence.StationResolver([Station(key, key, point()) for key in station_ids])
    inputs = [row(a, b, fare_fen=400) for a in station_ids for b in station_ids if a != b][:50]
    statement, _ = import_fare_evidence.import_evidence(CITY, inputs, resolver)
    matrix = FareMatrix(build_fares(config(), station_ids, statement, "fixture"), CITY, station_ids)
    references = [{**item, "evidence_id": "independent-fixture"} for item in inputs]
    assert import_fare_evidence.verify_fares(references, resolver, matrix)["passed"]
    assert not import_fare_evidence.verify_fares(references[:-1], resolver, matrix)["passed"]
    references[0]["fare_fen"] = 401
    assert import_fare_evidence.verify_fares(references, resolver, matrix)["agreement_rate"] == .98
    assert not import_fare_evidence.verify_fares(inputs, resolver, matrix)["passed"]
    import_fare_evidence.init_templates(tmp_path)
    assert read_json(tmp_path / "fare_evidence.json") == []
    assert read_json(tmp_path / "metro_truth.json")["cases"] == []
    assert len((tmp_path / "holdouts.csv").read_text().splitlines()) == 1
