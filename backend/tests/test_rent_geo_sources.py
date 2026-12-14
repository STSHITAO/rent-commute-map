"""Public marker projection, evidence and same-name ambiguity, offline."""

import pytest

from backend.app.db.release_files import atomic_json
from backend.collection import catalog_sources as geo


def test_keep_only_block_identity_and_coordinates():
    node = dict(
        district="鼓楼",
        projname="东苑一期",
        x="118.78",
        y="32.08",
        newcode="10",
        comarea="湖南路",
        price=1000,
        address="omit",
    )
    rows, count = geo.project_fang(
        {
            "code": "200",
            "data": {
                "zflist": {
                    "loupanList": {
                        "hit": [
                            node,
                            dict(node, district="玄武"),
                            dict(node, newcode=""),
                            dict(node, y="nan"),
                            dict(node, projname="东苑一幢"),
                            dict(node, district=""),
                        ]
                    }
                }
            },
        }
    )
    assert count == 6
    assert rows == [
        dict(raw_district="鼓楼", name="东苑一期", source_id="10", market="湖南路", lat=32.08, lng=118.78)
    ]
    assert geo.project(None, "东苑") == []
    municipal = dict(id=42, lat=32.08, lng=118.78, value="东苑一期")
    assert geo.project([municipal, dict(municipal, lng=0), dict(municipal, value="西苑")], "东苑") == [
        dict(source_id="42", name="东苑一期", lat=32.08, lng=118.78)
    ]


def test_keep_phases_and_exclude_ambiguous_or_conflicting_points():
    a = dict(
        name="东苑一期",
        district="鼓楼区",
        city="nanjing",
        source="fang_map",
        community_id="a",
        coord_type="bd09",
        lat=32.08,
        lng=118.78,
    )
    b = dict(a, community_id="b", name="东苑二期")
    c = dict(a, community_id="c", source="njzl_block")
    assert geo.additions([a, b, c], [b]) == ([a], {})
    assert geo.additions([a, dict(c, source="fang_map")], []) == ([], {"东苑一期": "duplicate_name"})
    assert geo.additions([a, dict(c, lat=32.10)], []) == ([], {"东苑一期": "point_conflict"})
    assert geo.additions([a], [dict(a, district="玄武区")]) == ([a], {})
    rules = [("甲花园", "东苑一期", "reviewed", "checked", "https://example.org")]
    assert geo.reviewed_aliases([dict(a, community_id="other")], rules) == {}
    assert (
        geo.reviewed_aliases([dict(a, community_id="reviewed", name="东苑一期")], rules)["甲花园"]["id"]
        == "reviewed"
    )


def test_repeated_marker_not_counted_twice_or_changed_silently(tmp_path, monkeypatch):
    monkeypatch.setattr(geo, "ROOT", tmp_path)
    monkeypatch.setattr(geo, "_position", lambda p, _: "inside" if p.lat > 32.05 else "boundary")
    row = dict(name="东苑一期", source_id="10", lat=32.08, lng=118.78)
    view = dict(
        blocks=[row, dict(row, source_id="11", lat=32.04)],
        retrieved_at="2026-12-12T00:00:00Z",
        source_url=geo.FANG,
    )
    for key in ("fang", "fang_blocks"):
        (tmp_path / key).mkdir()
        atomic_json(tmp_path / key / "view.json", view)
    points, rejected = geo.markers([])
    assert [p["source_id"] for p in points] == ["10"]
    assert points[0]["lat"] == 32.08 and points[0]["coord_type"] == "bd09"
    assert {r["source_id"] for r in rejected} == {"11"}
    view["blocks"][0]["name"] = "西苑二期"
    atomic_json(tmp_path / "fang_blocks/view.json", view)
    with pytest.raises(ValueError, match="Changed name or position"):
        geo.markers([])
