"""Offline checks for selecting public community queries by commute alone."""

from types import SimpleNamespace

import pytest

pytest.importorskip('scipy')

from backend.app.engine.interfaces import RoutingUnavailable
from backend.collection.targeting import public_name, reachable, targets


class _Router:
    def __init__(self, trips):
        self.trips = trips
        self.access = self

    def walks(self, point, limit):
        return SimpleNamespace(min=lambda: 16 if point == "far" else 15)

    def evaluate_many(self, points, work, **kwargs):
        results = []
        for point in points:
            duration = self.trips[point][work]
            if duration == "missing":
                continue
            if isinstance(duration, str):
                results.append(SimpleNamespace(status=duration, route=None))
            else:
                results.append(SimpleNamespace(status="ok", route=SimpleNamespace(minutes=duration)))
        return results


def _run(trips, samples=None, total=50, names=None):
    homes = {
        key: SimpleNamespace(id=key, district="甲区", point=key, name=(names or {}).get(key, "花园" + key))
        for key in trips
    }
    prices = {
        key: SimpleNamespace(
            **vars(homes[key]), independent_sample_count=n, rent=5000, observed_to="2026-12-01"
        )
        for key, n in (samples or {}).items()
    }
    city = SimpleNamespace(
        area_groups={"all": homes},
        groups={},
        mean_groups={("any", "entire", "listing"): prices},
        routing=_Router(trips),
    )
    body = SimpleNamespace(
        max_home_walk_minutes=15,
        max_monthly_rent=1000,
        max_total_commute_minutes=total,
        ordered_workplaces=[SimpleNamespace(max_commute_minutes=t) for t in (30, 40)],
        rental_type="entire",
    )
    return reachable(city, body, [0, 1])


def test_two_individual_caps_total_and_walk_limit_without_budget_filter():
    trips = {
        "far": (1, 1),
        "overA": (31, 1),
        "overB": (1, 41),
        "overSum": (30, 21),
        "noRoute": (2, "unreachable"),
        "edgeB": (10, 40),
        "edgeA": (30, 20),
    }
    result = _run(trips, {"edgeA": 2})
    assert (result["directory"], result["walkable"], result["reachable"]) == (7, 6, 2)
    assert (result["thin"], result["no_price"]) == (1, 1)
    a, b = result["items"]
    assert (a["community_id"], a["minutes"], a["baseline_mean"]) == ("edgeA", [30, 20], 5000)
    assert (b["community_id"], b["baseline_n"], b["baseline_mean"]) == ("edgeB", 0, None)
    assert {r["community_id"] for r in _run(trips, total=None)["items"]} == {"edgeA", "edgeB", "overSum"}


def test_order_by_worst_then_total_then_id_and_schedule_two_gaps_one_thin():
    trips = {"e": (19, 20), "d": (19, 20), "c": (10, 20), "b": (18, 18), "a": (1, 1), "f": (21, 1)}
    result = _run(trips, {"a": 1, "b": 3, "f": 2})
    assert [r["community_id"] for r in result["items"]] == list("abcdef")
    assert [r["community_id"] for r in targets(result["items"])] == list("cdaef")
    assert (result["thin"], result["no_price"]) == (2, 3)


def test_same_district_ambiguous_names_are_visible_but_not_queried():
    names = {"a": "花园（东区）", "b": "花园( 东区 )", "c": "花园二期"}
    result = _run({key: (1, 2) for key in names}, names=names)
    assert result["reachable"] == 3
    assert [r["community_id"] for r in targets(result["items"])] == ["c"]


@pytest.mark.parametrize("name", ["花园1栋", "花园2单元", "花园103室", "电话1234567", "联系微信", "../花园"])
def test_no_private_or_path_inputs(name):
    assert not public_name(name)


@pytest.mark.parametrize("error", ["failed", "missing"])
def test_incomplete_second_route_raises_instead_of_reporting_no_coverage(error):
    with pytest.raises(RoutingUnavailable):
        _run({"a": (1, 2), "b": (1, error)})
