"""Reviewed but entirely synthetic local inputs for WP1 deterministic tests."""

import json
from dataclasses import asdict
from datetime import datetime

import pytest

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRecord, SourceRegistry
from backend.app.db.quality_gate import HoldoutSample, ListingMatches
from backend.app.db.raw_store import RawObservationStore
from backend.app.db.release_files import atomic_json
from backend.app.db.release_publisher import ReleasePublisher
from backend.app.db.rent_contract import CollectionBatch, UnitPlan
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.build_metro_graph import build_access, build_places
from backend.tests.wp2_fixtures import CITY, city_config, point
from backend.tests.wp3_fixtures import pattern, stop_map, topology


NOW = datetime.fromisoformat("2026-12-09T04:00:00+00:00")
START = "2026-12-01"
END = "2026-12-07"
DISTRICTS = ["一区", "二区"]


def config():
    original = city_config()
    return original.model_copy(update={"rent_collection": original.rent_collection.model_copy(
        update={"required_districts": DISTRICTS},
    )})


def source_registry():
    return SourceRegistry(SourceRecord.model_validate({
        "source_id": key, "provider": "确定性测试夹具", "acquisition_url": None,
        "license_or_authorization": "测试与验收边界夹具", "approval_status": status,
        "verified_on": "2026-01-01" if status == "approved" else None,
        "allowed_purposes": ["production_aggregation", "local_observation", "validation"] if status == "approved" else [],
        "attribution": "fixture", "default_coord_type": "wgs84",
    }) for key, status in (("source_a", "approved"), ("source_b", "approved"),
                            ("unapproved", "pending"), ("benchmark_seed", "rejected")))


@pytest.fixture
def raw_store(tmp_path):
    return RawObservationStore(tmp_path / "local" / "raw_observations.db", CityConfigRegistry({CITY: config()}), source_registry())


def catalog(index, *, location=None, name=None, district=None, verification="verified"):
    return {
        "community_id": f"c{index:03}", "name": name or f"小区{index:03}", "aliases": [],
        "district": district or DISTRICTS[index % 2], "subdistrict": None,
        **asdict(location or point((index % 25) / 100)), "coord_type": "wgs84",
        "coordinate_source": "catalog-fixture", "verification_status": verification, "catalog_version": "catalog1",
    }


def observation(listing, index=0, *, rent=5000, at="2026-12-03T04:00:00Z", **updates):
    return {
        "city": CITY, "community_id": f"c{index:03}", "source_listing_id": listing, "observed_at": at,
        "district": DISTRICTS[index % 2], "layout": "2br", "rental_type": "entire", "price_type": "listing",
        "monthly_rent": rent, "area_sqm": 62, "listing_status": "active", **updates,
    }


def batch(batch_id, *, source="source_a", layouts=("2br",), districts=DISTRICTS, status="complete", **overrides):
    scopes = [
        {"district": district, "layout": layout, "rental_type": rental_type, "price_type": price_type}
        for district in districts for layout in layouts
        for rental_type in ("entire", "shared", "serviced_apartment") for price_type in ("listing", "transaction")
    ]
    return CollectionBatch.model_validate({
        "batch_id": batch_id, "source_id": source, "city": CITY, "window_from": START, "window_to": END,
        "declared_scopes": scopes, "started_at": "2026-11-30T16:00:00Z",
        "finished_at": "2026-12-08T07:00:00Z" if status == "complete" else None, "status": status,
        **overrides,
    })


def encode(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()


def decode(data):
    return (json.loads(line) for line in data.splitlines())


def ingest(store, spec, rows):
    return store.import_batch(spec, encode(rows), decode, now=NOW)


def plan(*batch_ids, layout="2br", version="r2", **changes):
    return UnitPlan.model_validate({
        "city": CITY, "layout": layout, "rental_type": "entire", "price_type": "listing",
        "rent_version": version, "window_from": START, "window_to": END,
        "batch_ids": list(batch_ids), "review_id": "fixture-review",
        **changes,
    })


def metro_inputs(directory, homes=(), *, version="m1"):
    directory.mkdir(parents=True, exist_ok=True)
    artifact = topology(
        [pattern("10", "1", range(1, 5)), pattern("11", "1", range(4, 0, -1), direction="inbound")],
        stop_map(point(.05), point(.3), point(.6), point(9)),
        fare_scopes={"10": "test_scope", "11": "test_scope"},
    )
    artifact["version"] = version
    station_ids = [row["station_id"] for row in artifact["stations"]]
    fares = build_fares(config(), station_ids, {"city": CITY, "schema_version": 1, "station_pairs": []}, f"f-{version}")
    places = build_places(config(), artifact, [], f"p-{version}")
    access = build_access(config(), artifact, {
        "city": CITY, "catalog_version": "catalog1", "communities": [
            {"community_id": row["community_id"], "point": {key: row[key] for key in ("lat", "lng")}}
            for row in homes
        ],
    }, f"a-{version}", "walk1")
    traffic = {}
    for kind, data in (("metro", artifact), ("fare", fares), ("access", access), ("places", places)):
        name = f"{kind}.json"
        traffic[f"{kind}_version"] = data.get("version") or data["fare_version"]
        traffic[f"{kind}_path"] = name
        atomic_json(directory / name, data)
    return {CITY: traffic}


def fill_unit(store, batch_id, layout, *, base_rent=5000, districts=DISTRICTS,
              at="2026-12-03T04:00:00Z", samples_per_home=15):
    rows = [
        observation(f"{batch_id}-{i}-{j}", i, rent=base_rent, at=at, layout=layout)
        for i in range(200) if DISTRICTS[i % 2] in districts for j in range(samples_per_home)
    ]
    ingest(store, batch(batch_id, layouts=(layout,), districts=districts), rows)


def holdouts(layout="2br", *, rent=5000, count=100, prefix="truth"):
    return [
        HoldoutSample(
            source_id="source_b", source_listing_id=f"{prefix}-{layout}-{index}", city=CITY,
            layout=layout, rental_type="entire", price_type="listing", evidence_id=f"e-{prefix}-{index}",
            community_id=f"c{index % 200:03}", monthly_rent=rent, observed_at="2026-12-04T01:00:00Z",
        )
        for index in range(count)
    ]


@pytest.fixture
def catalog200(raw_store):
    rows = [catalog(index) for index in range(200)]
    raw_store.import_catalog(CITY, rows)
    return rows


@pytest.fixture
def transport(tmp_path, catalog200):
    directory = tmp_path / "transport"
    return directory, metro_inputs(directory, catalog200)


def supply_fixture_review(monkeypatch):
    """Substitute external reviewers only for disposable legacy WP1/WP4A tests."""
    from backend.app.db import production_preflight
    monkeypatch.setattr(production_preflight, "review", lambda root, bound, manifest: production_preflight.digest(bound))


@pytest.fixture
def accepted_release(tmp_path, raw_store, transport, monkeypatch):
    supply_fixture_review(monkeypatch)
    traffic_dir, traffic = transport
    fill_unit(raw_store, "accepted-1", "1br", base_rent=4500)
    fill_unit(raw_store, "accepted-2", "2br")
    publisher = ReleasePublisher(tmp_path, raw_store.cities, raw_store.sources)
    result = publisher.publish(
        "r1", store=raw_store, plans=[plan("accepted-1", layout="1br", version="one-initial"),
                                    plan("accepted-2", version="two-initial")],
        holdouts=[*holdouts("1br", rent=4500), *holdouts()], matches=ListingMatches(), traffic=traffic,
        traffic_dir=traffic_dir, algorithm_version="wp1", now=NOW,
    )
    assert result["published"], result
    return publisher
