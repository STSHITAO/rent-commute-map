from dataclasses import asdict

import pytest

from backend.scripts import osm_districts
from backend.tests.wp2_fixtures import CITY, city_config, point


def pending(index=0):
    return {
        "community_id": f"osm-w-{index + 1}",
        "name": "同名一期",
        "aliases": ["旧名一期"],
        "district": "待核验",
        **asdict(point()),
        "coord_type": "wgs84",
        "coordinate_source": "© OpenStreetMap contributors (ODbL)",
        "verification_status": "pending",
        "catalog_version": "catalog1",
    }


def district_spec():
    return {"city": CITY, "admin_level": "6", "relations": {"101": "一区"}, "attribution": "© OpenStreetMap"}


def test_real_area_reader_holes_boundary_and_provenance(tmp_path):
    import osmium
    from osmium.osm.mutable import Node, Relation, Way

    path = tmp_path / "areas.osm.pbf"
    with osmium.SimpleWriter(path) as writer:
        for start, size in [(1, 0.1), (5, 0.01)]:
            for offset, (dx, dy) in enumerate([(-1, -1), (1, -1), (1, 1), (-1, 1)]):
                writer.add_node(Node(id=start + offset, location=(120 + dx * size, 30 + dy * size)))
        writer.add_way(Way(id=1, nodes=[1, 2, 3, 4, 1]))
        writer.add_way(Way(id=2, nodes=[5, 6, 7, 8, 5]))
        for key in (101, 202):
            writer.add_relation(
                Relation(
                    id=key,
                    members=[("w", 1, "outer"), ("w", 2, "inner")],
                    tags={
                        "type": "boundary",
                        "boundary": "administrative",
                        "admin_level": "6",
                        "name": "一区",
                    },
                )
            )
    spec = district_spec()
    areas = osm_districts.read_districts(path, spec)
    assert list(areas) == [101]
    rows = [{**pending(index), "lng": lng} for index, lng in enumerate([120.05, 120, 120.1, 120.01, 120.2])]
    rows.extend(
        [{**pending(5), "lng": 120.05, "district": "二区"}, {**pending(6), "lng": 120.05, "district": "一区"}]
    )
    output, report = osm_districts.enrich(city_config(), rows, spec, areas)
    assert output[0] == {**rows[0], "district": "一区"}
    assert rows[0]["district"] == "待核验"
    assert [item["district"] for item in output] == ["一区", *(["待核验"] * 5), "一区"]
    assert all(item["verification_status"] == "pending" for item in output)
    assert report["by_reason"] == {
        "outside_districts": 2,
        "boundary": 2,
        "spatial_fill": 1,
        "tag_conflict": 1,
        "tag_agrees": 1,
    }
    assert report["evidence"]["osm-w-1"]["relations"] == {"101": "inside"}
    spec["relations"]["202"] = "二区"
    with pytest.raises(ValueError, match="identity changed"):
        osm_districts.read_districts(path, spec)
    spec["relations"] = {"303": "三区"}
    with pytest.raises(ValueError, match="Missing"):
        osm_districts.read_districts(path, spec)


def test_overlapping_districts_keep_both_candidates_and_original_names(monkeypatch):
    spec = {**district_spec(), "relations": {"101": "一区", "202": "二区"}}
    monkeypatch.setattr(osm_districts, "_position", lambda point, polygons: "inside")
    rows = [pending(), {**pending(1), "name": "同名二期"}]
    output, report = osm_districts.enrich(city_config(), rows, spec, {101: [], 202: []})
    assert output == rows
    assert report["by_reason"] == {"overlap": 2}
    assert report["evidence"]["osm-w-2"]["relations"] == {"101": "inside", "202": "inside"}


@pytest.mark.parametrize(
    "invalid", [{"coord_type": "gcj02"}, {"verification_status": "verified"}, {"community_id": "other"}]
)
def test_reject_non_osm_or_verified_inputs(invalid):
    with pytest.raises(ValueError, match="pending"):
        osm_districts.enrich(city_config(), [{**pending(), **invalid}], district_spec(), {101: []})
