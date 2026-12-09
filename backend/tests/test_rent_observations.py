from dataclasses import asdict

import pytest

from backend.app.db.quality_gate import ListingIdentity, ListingMatches, MatchEvidence
from backend.app.db.rent_aggregation import prepare_unit
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.services.geo import distance_km, Point, wgs84_to_bd09
from backend.tests.wp1_fixtures import CITY, NOW, batch, catalog, decode, encode, ingest, observation, plan
from backend.tests.wp2_fixtures import point
from backend.tests.wp3_fixtures import minimal_topology, network_from_data


def test_partial_batch_retry_and_across_batch_identity_links(raw_store):
    raw_store.import_catalog(CITY, [catalog(0)])
    a, b = observation("same"), observation("second")
    initial = ingest(raw_store, batch("first", status="partial"), [a])
    assert initial["matched"] == 1 and not initial["replayed"]
    assert ingest(raw_store, batch("first", status="partial"), [a])["replayed"]
    with pytest.raises(ValueError, match="APPEND_ONLY"):
        ingest(raw_store, batch("first"), [b])
    assert ingest(raw_store, batch("first"), [a, b])["matched"] == 2
    ingest(raw_store, batch("second"), [a])
    with raw_store.read() as db:
        assert db.execute("SELECT count(*) FROM rent_observations").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM batch_observation_links").fetchone()[0] == 3
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(ValueError, match="FINAL_STATE"):
        ingest(raw_store, batch("first"), [a, b, observation("new")])


def test_latest_inactive_never_falls_back_even_across_sources_and_pages(raw_store, tmp_path):
    raw_store.import_catalog(CITY, [catalog(0)])
    repeated = observation("same", rent=2100)
    ingest(raw_store, batch("page1"), [repeated, repeated, observation("mirrored", rent=3500)])
    ingest(raw_store, batch("page2"), [
        observation("same", at="2026-12-04T04:00:00Z", listing_status="inactive"),
        observation("keep", rent=5000),
    ])
    ingest(raw_store, batch("partner", source="source_b"), [
        observation("mirror-b", at="2026-12-05T04:00:00Z", listing_status="inactive", community_id=None, monthly_rent=None),
        observation("partner-one", rent=6000),
    ])
    links = ListingMatches([MatchEvidence(evidence_id="verified-link", listings=[
        ListingIdentity(source_id="source_a", source_listing_id="mirrored"),
        ListingIdentity(source_id="source_b", source_listing_id="mirror-b"),
    ])])
    network = network_from_data(tmp_path, minimal_topology())
    summary = prepare_unit(raw_store, plan("page1", "page2", "partner"), network, [], links, now=NOW)
    assert summary.manifest["quality"]["independent_sample_count"] == 2
    assert summary.grids[0]["rent_median"] == 5500
    assert not summary.rents


def test_queue_keeps_only_structured_fields_and_resolves_corrected_scope(raw_store):
    raw_store.import_catalog(CITY, [catalog(0)])
    row = observation(
        "review", rental_type="unknown", community_id=None, lat=91,
        listing_description="不要保留这段", photo="secret.jpg", phone="13812345678", agent_name="Private",
    )
    assert ingest(raw_store, batch("queue"), [row])["unmatched"] == 1
    with raw_store.read() as db:
        pending = db.execute("SELECT * FROM unmatched_observations").fetchone()
        assert pending["reason_code"] == "UNKNOWN_RENT_SCOPE"
        assert all(text not in pending["normalized_payload_json"] for text in ("13812345678", "secret.jpg", "Private", "不要保留"))
    raw_store.resolve(pending["unmatched_id"], "c000", corrections={"rental_type": "entire"}, now=NOW)
    with raw_store.read() as db:
        assert db.execute("SELECT status FROM unmatched_observations").fetchone()[0] == "matched"
        assert db.execute("SELECT rental_type FROM rent_observations").fetchone()[0] == "entire"


def test_same_named_catalog_places_stay_independent_and_local_coordinates_normalize(raw_store):
    first, second = point(), point(1)
    bd = wgs84_to_bd09(second)
    raw_store.import_catalog(CITY, [
        catalog(0, name="同名", location=first),
        {**catalog(1, name="同名", location=second, district="一区"), "lat": bd.lat, "lng": bd.lng, "coord_type": "bd09"},
    ])
    ingest(raw_store, batch("name"), [
        observation("near-one", community_id=None, community_name="同名", **asdict(first)),
        observation("near-two", community_id=None, community_name="同名", **asdict(second)),
        observation("ambiguous", community_id=None, community_name="同名"),
    ])
    with raw_store.read() as db:
        rows = dict(db.execute("SELECT source_listing_id,community_id FROM rent_observations"))
        assert rows == {"near-one": "c000", "near-two": "c001"}
        coordinate = db.execute("SELECT lat,lng FROM community_catalog WHERE community_id='c001'").fetchone()
        assert distance_km(Point(lat=coordinate[0], lng=coordinate[1]), second) < .01
        assert db.execute("SELECT reason_code FROM unmatched_observations").fetchone()[0] == "UNMATCHED_COMMUNITY"


@pytest.mark.parametrize("rental_type", ["entire", "shared", "serviced_apartment"])
@pytest.mark.parametrize("price_type", ["listing", "transaction"])
def test_layout_rental_and_price_aggregation_are_independent(raw_store, tmp_path, rental_type, price_type):
    raw_store.import_catalog(CITY, [catalog(0)])
    combinations = [(rental, price) for rental in ("entire", "shared", "serviced_apartment")
                    for price in ("listing", "transaction")]
    rents = {pair: (index + 1) * 1000 for index, pair in enumerate(combinations)}
    ingest(raw_store, batch("separate", layouts=("1br", "2br")), [
        observation(f"listing-{index}-{j}", rental_type=rental, price_type=price, rent=rents[rental, price])
        for index, (rental, price) in enumerate(combinations) for j in range(3)
    ] + [observation("other-layout", rental_type=rental_type, price_type=price_type, layout="1br", rent=55000)])
    result = prepare_unit(
        raw_store, plan("separate", rental_type=rental_type, price_type=price_type),
        network_from_data(tmp_path, minimal_topology()), [], ListingMatches(), now=NOW,
    )
    assert result.rents[0]["rent_median"] == rents[rental_type, price_type]
    assert result.rents[0]["independent_sample_count"] == 3
