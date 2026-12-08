import numpy as np
import pytest
from pydantic import ValidationError

from backend.app.engine.interfaces import RoutingProvider
from backend.app.engine.optimizer import CandidateCommunity, optimize, pareto_frontier
from backend.app.schemas.optimize import OptimizeRequest


class MockRoutingProvider(RoutingProvider):
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get_commute_minutes(
        self, origin: tuple[float, float], mode: str, target_ids: list[str]
    ) -> dict[str, float]:
        self.calls.append((origin, mode, target_ids))
        return {
            target_id: self.routes[(origin, mode, target_id)]
            for target_id in target_ids
            if (origin, mode, target_id) in self.routes
        }


@pytest.fixture
def optimization_case():
    request = OptimizeRequest.model_validate(
        {
            "workplaces": [
                {
                    "name": "A",
                    "latitude": 22.3,
                    "longitude": 114.14,
                    "mode": "metro",
                    "max_commute_minutes": 40,
                    "time_value_yuan_per_hour": 60,
                },
                {
                    "name": "B",
                    "latitude": 22.3,
                    "longitude": 114.18,
                    "mode": "cycling",
                    "max_commute_minutes": 40,
                    "time_value_yuan_per_hour": 90,
                },
            ],
            "max_total_commute_minutes": 75,
            "max_monthly_rent": 6500,
            "layout": "两居",
        }
    )
    # ID, monthly rent, minutes to A, minutes to B, combined monthly fare.
    rows = [
        ("mid_west", 6800, 29, 31, 300),
        ("mid_center", 7000, 27, 33, 300),
        ("mid_east", 7200, 31, 29, 300),
        ("hub", 5400, 29, 31, 300),
        ("cheapest", 5100, 38, 37, 450),
        ("fastest", 6200, 23, 25, 450),
        ("balanced", 5800, 31, 31, 320),
        ("dominated", 5450, 30, 32, 0),
        ("over_budget", 6501, 1, 1, 0),
        ("wrong_layout", 4000, 1, 1, 0),
        ("over_person", 4500, 41, 0, 0),
        ("over_total", 4500, 37, 39, 0),
        ("unreachable", 4000, None, 20, 0),
        ("negative", 4000, -1, 20, 0),
        ("nan", 4000, np.nan, 20, 0),
        ("infinite", 4000, np.inf, 20, 0),
        ("at_limits", 6500, 40, 35, 350),
        ("far_1", 6400, 37, 37, 300),
        ("far_2", 6000, 35, 37, 300),
        ("far_3", 6300, 31, 35, 300),
    ]
    candidates = {}
    routes = {}
    for index, (community_id, rent, minutes_a, minutes_b, fare) in enumerate(rows):
        longitude = 114.158 + index * 0.002 if index < 3 else 114.19 + index * 0.001
        candidate = CandidateCommunity(
            id=community_id,
            name="冷门轨道枢纽" if community_id == "hub" else community_id,
            latitude=22.3,
            longitude=longitude,
            monthly_rent=rent,
            layout="一居" if community_id == "wrong_layout" else "两居",
            monthly_fare=fare,
        )
        candidates[candidate.id] = candidate
        origin = (candidate.longitude, candidate.latitude)
        if minutes_a is not None:
            routes[origin, "metro", "0"] = minutes_a
        routes[origin, "cycling", "1"] = minutes_b

    return request, candidates, MockRoutingProvider(routes)


@pytest.mark.parametrize(
    "candidate_id, routed",
    [
        ("over_budget", False),
        ("wrong_layout", False),
        ("over_person", True),
        ("over_total", True),
        ("unreachable", True),
        ("negative", True),
        ("nan", True),
        ("infinite", True),
    ],
)
def test_hard_constraints_exclude_ineligible_candidates(optimization_case, candidate_id, routed):
    request, candidates, routing = optimization_case

    result = optimize(request, [candidates[candidate_id]], routing)

    assert result.lowest_rent is None
    assert result.shortest_commute is None
    assert result.most_balanced is None
    assert result.best_value is None
    assert bool(routing.calls) is routed


def test_hard_constraint_limits_are_inclusive(optimization_case):
    request, candidates, routing = optimization_case

    result = optimize(request, [candidates["at_limits"]], routing)

    assert result.lowest_rent.community.id == "at_limits"
    assert result.lowest_rent.total_commute_minutes == 75
    assert [detail.commute_minutes for detail in result.lowest_rent.commutes] == [40, 35]


def test_three_dimensional_pareto_dominance_and_equal_points():
    objectives = np.array(
        [
            [6, 5, 3],  # Dominated in rent, total time, or commute difference.
            [4, 6, 3],
            [5, 6, 3],  # Dominated by 1 and 4.
            [5, 5, 2],
            [5, 5, 3],  # Dominated by 3 in commute difference only.
            [5, 5, 2],  # Equal points do not dominate each other.
            [6, 4, 3],
            [6, 5, 2],  # Dominated by 3 in rent only.
            [5, 6, 2],  # Dominated by 3 in commute time only.
        ],
        dtype=float,
    )

    np.testing.assert_array_equal(pareto_frontier(objectives), [1, 3, 5, 6])
    assert pareto_frontier(np.empty((0, 3))).size == 0


def test_four_recommendations_and_rent_savings(optimization_case):
    request, candidates, routing = optimization_case

    result = optimize(request, list(candidates.values()), routing)

    assert len(candidates) == 20
    assert result.lowest_rent.community.id == "cheapest"
    assert result.shortest_commute.community.id == "fastest"
    assert result.most_balanced.community.id == "balanced"
    assert result.best_value.community.id == "hub"

    hub = result.best_value
    assert [detail.workplace.name for detail in hub.commutes] == ["A", "B"]
    assert [detail.workplace.mode.value for detail in hub.commutes] == ["metro", "cycling"]
    assert [detail.commute_minutes for detail in hub.commutes] == [29, 31]
    assert hub.total_commute_minutes == 60
    assert hub.max_commute_diff_minutes == 2
    assert hub.monthly_fare == 300
    assert hub.generalized_monthly_cost == pytest.approx(9022)
    dominated_cost = optimize(request, [candidates["dominated"]], routing).best_value
    assert dominated_cost.generalized_monthly_cost == pytest.approx(8882)

    assert result.baseline_monthly_rent == 7000
    assert result.lowest_rent.monthly_rent_savings == 1900
    assert result.shortest_commute.monthly_rent_savings == 800
    assert result.most_balanced.monthly_rent_savings == 1200
    assert hub.monthly_rent_savings == 1600
    midpoint_request = request.model_copy(update={"max_monthly_rent": 7000})
    midpoint_offer = optimize(midpoint_request, [candidates["mid_center"]], routing).best_value
    assert midpoint_offer.total_commute_minutes == hub.total_commute_minutes
    assert midpoint_offer.community.monthly_rent - hub.community.monthly_rent == 1600


def test_baseline_uses_nearby_same_layout_offers_before_constraints(optimization_case):
    request, candidates, routing = optimization_case
    other_layout = CandidateCommunity(
        id="nearby_studio",
        name="nearby_studio",
        longitude=114.16,
        latitude=22.3,
        monthly_rent=3000,
        layout="一居",
        monthly_fare=0,
    )
    midpoint_offer = candidates["mid_center"]

    result = optimize(request, [other_layout, midpoint_offer], routing)

    assert result.baseline_monthly_rent == 7000
    assert result.lowest_rent is None
    assert routing.calls == []


def test_baseline_expands_search_radius_to_three_kilometers(optimization_case):
    request, candidates, routing = optimization_case
    hub = candidates["hub"]
    offer_within_3km = hub.model_copy(
        update={"id": "within_3km", "longitude": 114.18, "monthly_rent": 6600}
    )

    result = optimize(request, [hub, offer_within_3km], routing)

    assert result.baseline_monthly_rent == 6600
    assert result.best_value.monthly_rent_savings == 1200


def test_baseline_uses_nearest_five_same_layout_offers(optimization_case):
    request, candidates, routing = optimization_case
    hub = candidates["hub"]
    far_offers = [
        hub.model_copy(update={
            "id": f"far_{index}", "longitude": 114.22 + index * 0.01, "monthly_rent": rent,
        })
        for index, rent in enumerate((8000, 7000, 9000, 10000, 15000))
    ]
    result = optimize(request, [*reversed(far_offers), hub], routing)

    assert result.baseline_monthly_rent == 8000
    assert result.best_value.monthly_rent_savings == 2600


def test_baseline_null_when_city_has_no_matching_layout(optimization_case):
    request, candidates, routing = optimization_case

    result = optimize(request, [candidates["wrong_layout"]], routing)

    assert result.baseline_monthly_rent is None
    assert result.best_value is None


def test_empty_candidates(optimization_case):
    request, _, routing = optimization_case

    assert set(optimize(request, [], routing).model_dump().values()) == {None}
    assert routing.calls == []


def test_one_workplace_and_deterministic_tie_break(optimization_case):
    request, candidates, routing = optimization_case
    request = request.model_copy(update={"workplaces": [request.workplaces[0]]})
    hub = candidates["hub"]
    tied_offer = hub.model_copy(update={"id": "another_hub"})

    for ordered_candidates in ([hub, tied_offer], [tied_offer, hub]):
        result = optimize(request, ordered_candidates, routing)
        assert result.most_balanced.max_commute_diff_minutes == 0
        for category in ("lowest_rent", "shortest_commute", "most_balanced", "best_value"):
            assert getattr(result, category).community.id == "another_hub"


def test_accepts_many_workplaces_and_groups_routing_by_mode(optimization_case):
    request, candidates, _ = optimization_case
    data = request.model_dump(mode="json")
    modes = ["walking", "driving", "metro", "cycling", "metro"]
    data["workplaces"] = [
        {**data["workplaces"][0], "mode": mode, "name": str(index)}
        for index, mode in enumerate(modes)
    ]
    request = OptimizeRequest.model_validate(data)
    hub = candidates["hub"]
    origin = (hub.longitude, hub.latitude)
    routing = MockRoutingProvider(
        {(origin, mode, str(index)): index + 1.0 for index, mode in enumerate(modes)}
    )

    result = optimize(request, [hub], routing)

    assert [detail.commute_minutes for detail in result.best_value.commutes] == [1, 2, 3, 4, 5]
    assert result.best_value.max_commute_diff_minutes == 4
    assert result.best_value.total_commute_minutes == 15
    assert (origin, "metro", ["2", "4"]) in routing.calls
    assert len(routing.calls) == 4


@pytest.mark.parametrize(
    "field, invalid_value",
    [
        ("latitude", 90.01),
        ("longitude", -180.01),
        ("latitude", np.nan),
        ("longitude", "114.16"),
        ("mode", "bus"),
        ("max_commute_minutes", -1),
        ("time_value_yuan_per_hour", np.inf),
    ],
)
def test_request_rejects_invalid_workplace_fields(optimization_case, field, invalid_value):
    request, _, _ = optimization_case
    data = request.model_dump(mode="json")
    data["workplaces"][0][field] = invalid_value

    with pytest.raises(ValidationError):
        OptimizeRequest.model_validate(data)


def test_request_requires_at_least_one_workplace(optimization_case):
    request, _, _ = optimization_case

    with pytest.raises(ValidationError):
        OptimizeRequest.model_validate({**request.model_dump(), "workplaces": []})
