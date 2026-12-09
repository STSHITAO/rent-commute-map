import json
import sqlite3

import pytest

from backend.app.db.quality_gate import ListingMatches
from backend.app.db.release_files import atomic_json, file_descriptor
from backend.app.db.release_guards import validate_release
from backend.app.db.release_reader import LocalReleaseSource
from backend.app.db.rent_aggregation import prepare_unit
from backend.app.engine.metro_provider import MetroNetwork
from backend.tests.wp1_fixtures import (
    CITY, DISTRICTS, NOW, batch, fill_unit, holdouts, ingest, observation, plan,
)


@pytest.mark.parametrize("kind, expected", [
    ("benchmark_metadata", "BENCHMARK_SEED_NOT_PUBLISHABLE"),
    ("benchmark_source", "BENCHMARK_SEED_NOT_PUBLISHABLE"),
    ("unapproved", "SOURCE_NOT_APPROVED"),
])
def test_benchmark_and_unapproved_source_cannot_enter_production(tmp_path, raw_store, transport, kind, expected):
    source = {"benchmark_metadata": "source_a", "benchmark_source": "benchmark_seed", "unapproved": "unapproved"}[kind]
    rows = [observation("one", **({"data_tier": "benchmark_seed"} if kind == "benchmark_metadata" else {}))]
    ingest(raw_store, batch("guarded", source=source), rows)
    from backend.app.db.release_publisher import ReleasePublisher
    publisher = ReleasePublisher(tmp_path, raw_store.cities, raw_store.sources)
    with pytest.raises(ValueError, match=expected):
        publisher.publish("bad", store=raw_store, plans=[plan("guarded")], holdouts=[], matches=ListingMatches(),
                          traffic_dir=transport[0], traffic=transport[1], algorithm_version="wp1", now=NOW)
    assert not publisher.pointer.exists()


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE rent_observations(source_listing_id TEXT)",
    "ALTER TABLE communities ADD COLUMN agent_phone TEXT",
    "CREATE VIEW exposed AS SELECT name FROM communities",
])
def test_exact_database_schema_refuses_raw_observations_pii_and_extra_views(accepted_release, ddl):
    directory = accepted_release.releases / "r1"
    db_path = directory / "rent_map.db"
    with sqlite3.connect(db_path) as db:
        db.execute(ddl)
    path = directory / "release_manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["artifacts"]["rent_map.db"] = file_descriptor(db_path)
    atomic_json(path, manifest)
    with pytest.raises(ValueError, match="INVALID_PRODUCTION_SCHEMA_OR_PRIVATE_FIELDS"):
        validate_release(directory, "r1", accepted_release.cities, accepted_release.sources, NOW)


def test_three_to_five_are_reference_and_one_to_two_are_regional_only(raw_store, transport):
    rows = [observation(f"{community}-{index}", community, rent=rent, area_sqm=area)
            for community, count, rent, area in ((0, 6, 5000, 60), (2, 4, 1500, 40), (4, 2, 1000, 30))
            for index in range(count)]
    ingest(raw_store, batch("tiers"), rows)
    unit = prepare_unit(raw_store, plan("tiers"), MetroNetwork.load(transport[0] / "metro.json"), [],
                        ListingMatches(), now=NOW)
    assert {row["community_id"]: row["confidence"] for row in unit.rents} == {"c000": "qualified", "c002": "reference"}
    assert unit.manifest["quality"]["qualified_communities"] == 1
    assert sum(row["independent_sample_count"] for row in unit.grids) == 12
    assert unit.stations[0]["rent_median"] == 3250  # Raw observations, with no interpolated neighbours.
    assert ("c004", 2) not in [(row["community_id"], row["independent_sample_count"]) for row in unit.rents]


def test_single_district_cannot_replace_old_full_city_snapshot(accepted_release, raw_store):
    old = accepted_release.pointer.read_bytes()
    fill_unit(raw_store, "partial-city", "2br", districts=DISTRICTS[:1], samples_per_home=30)
    result = accepted_release.publish("partial", store=raw_store, plans=[plan("partial-city")],
                                     holdouts=holdouts(), matches=ListingMatches(), now=NOW)
    assert not result["published"]
    assert "INCOMPLETE_CITY_SCOPE" in result["reports"][0]["quality"]["blockers"]
    assert accepted_release.pointer.read_bytes() == old
    assert LocalReleaseSource(accepted_release.root).pin().release_id == "r1"


def test_source_registry_template_requires_approval_and_strict_schema(tmp_path):
    from backend.app.config.source_registry import SourceRegistry
    from pydantic import ValidationError

    registry = SourceRegistry.load()
    with pytest.raises(ValueError, match="SOURCE_NOT_APPROVED"):
        registry.require("lianjia", "production_aggregation", NOW.date())
    path = tmp_path / "invalid.yaml"
    path.write_text("schema_version: 1\nsources: []\nunexpected: true\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        SourceRegistry.load(path)
    path.write_text("schema_version: 1\nschema_version: 1\nsources: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        SourceRegistry.load(path)
