import random

import h3
import pytest

from backend.app.engine.optimizer import FullCohortOptimizer
from backend.app.engine.rent_optimizer import optimize_rents
from backend.app.schemas.optimize_output import release_metadata, render_optimize
from backend.tests.wp2_fixtures import TablePlanner, city_config, home, point, request_model, route, workplace


def solve(request, homes, table, works):
    planner = TablePlanner(table)
    return FullCohortOptimizer(request, homes, planner, works).solve()


def test_original_pareto_counterexample_is_fixed_exact_costs():
    offices = (point(4), point(5))
    req = request_model(workplace("A", offices[0], value=60), workplace("B", offices[1], days=20, value=99))
    guide, formerly_excluded = home("hub", 5400, point(1)), home("formerly_excluded", 5450, point(2))
    table = {
        (guide.point, offices[0]): route(29, 500), (guide.point, offices[1]): route(31, 200),
        (formerly_excluded.point, offices[0]): route(30, 0), (formerly_excluded.point, offices[1]): route(32, 0),
    }
    result = solve(req, [guide, formerly_excluded], table, offices)
    assert result.schemes["lowest_rent"].generalized_cost == 9022
    assert result.schemes["best_value"].generalized_cost == 8882
    assert result.schemes["best_value"].candidate.id == "formerly_excluded"


def test_rank_33_plus_and_infeasible_grid_center_do_not_disqualify_home():
    offices = [point(15)]
    req = request_model(workplace(at=offices[0], limit=30))
    homes = [home(f"home-{i:02d}", 4000 + i, point(i * 1.95 - 38)) for i in range(40)]
    homes.append(home("rank-41", 2500, point(45)))
    assert len({row.h3_cell for row in homes}) == 41
    centers = {h3.cell_to_latlng(row.h3_cell) for row in homes}
    table = {(row.point, offices[0]): route(20) for row in homes}
    planner = TablePlanner(table)
    result = optimize_rents(req, city_config(), homes, planner, offices)
    rendered = render_optimize(req, result, release_metadata(req, None, None, None), debug=False)
    assert rendered.schemes.lowest_rent.community.id == "rank-41"
    assert rendered.feasible_h3_cells == sorted(row.h3_cell for row in homes)
    assert len(planner.calls[0][0]) == 41
    assert not any((at.lat, at.lng) in centers for at in planner.calls[0][0])


def test_float_boundaries_ties_and_unknown_fare():
    target = point(4)
    req = request_model(workplace(at=target, limit=30), max_monthly_rent=5000, max_home_walk_minutes=15)
    homes = [
        home("a-unknown", 5000, point(1)), home("z-known", 5000, point(2)),
        home("time-over", 3000, point(3)), home("rent-over", 5000.000001, point(4)),
        home("walk-over", 3100, point(5)),
    ]
    table = {
        (row.point, target): value for row, value in zip(homes, [
            route(30, None, 15), route(30, 333, 15), route(30.000001), route(10), route(30, 333, 15.000001),
        ], strict=True)
    }
    for ordering in (homes, list(reversed(homes))):
        result = solve(req, ordering, table, [target])
        assert result.evaluation.feasible.sum() == 2
        assert result.schemes["lowest_rent"].candidate.id == result.schemes["shortest_commute"].candidate.id == "z-known"
        assert "most_balanced" not in result.schemes and "best_value" not in result.schemes
        assert result.fare_complete_count == 1
        assert [row.candidate.id for row in result.pareto] == ["z-known"]
        assert result.pareto[0].cash_cost == 5146.52
        assert "CASH_TIE_INCOMPLETE" in result.evaluation.warnings


@pytest.mark.parametrize("couple", [False, True])
def test_independent_bruteforce_matches_every_scheme_and_pareto(couple):
    rng = random.Random(491 + couple)
    offices = (point(4), point(5)) if couple else (point(4),)
    limits = (45, 52) if couple else (45,)
    total_limit = 83 if couple else None
    days = (22, 20) if couple else (22,)
    time_values = (60, 0) if couple else (60,)
    request = request_model(*(
        workplace(uid, office, limit, d, v)
        for uid, office, limit, d, v in zip("AB", offices, limits, days, time_values)
    ), max_monthly_rent=4800, max_total_commute_minutes=total_limit)

    for _ in range(30):
        candidates, table, eligible = [], {}, []
        for index in range(45):
            room = home(f"h{index:02}", rng.randrange(2100, 5401, 100), point(index / 10))
            times = [rng.randrange(5, 66) for _ in offices]
            fares = [rng.choice([200, 300, 400, 500]) for _ in offices]
            walks = [rng.randrange(3, 20) for _ in offices]
            candidates.append(room)
            for office, time, fare, walk in zip(offices, times, fares, walks, strict=True):
                table[room.point, office] = route(time, fare, walk)
            total = sum(times)
            if (
                room.rent <= 4800 and (total_limit is None or total <= total_limit)
                and all(time <= limit and walk <= 15 for time, limit, walk in zip(times, limits, walks, strict=True))
            ):
                cash = room.rent + sum(2 * d * f for d, f in zip(days, fares, strict=True)) / 100
                time_cost = sum((2 * d * t / 60) * v for d, t, v in zip(days, times, time_values, strict=True))
                gap = abs(times[0] - times[1]) if couple else None
                eligible.append((room.id, room.rent, total, cash, gap, cash + time_cost))
        result = solve(request, candidates, table, offices)
        assert result.evaluation.feasible.sum() == len(eligible)
        if not eligible:
            assert not result.schemes
            continue
        keys = {
            "lowest_rent": lambda r: (r[1], r[2], r[3], r[0]),
            "shortest_commute": lambda r: (r[2], r[1], r[3], r[0]),
            "best_value": lambda r: (r[5], r[2], r[1], r[0]),
        }
        if couple:
            keys["most_balanced"] = lambda r: (r[4], r[2], r[1], r[0])
        assert {key: ranked.candidate.id for key, ranked in result.schemes.items()} == {
            key: min(eligible, key=ordering)[0] for key, ordering in keys.items()
        }
        objective = lambda row: (row[3], row[2], row[4]) if couple else (row[3], row[2])
        oracle = [
            row for row in eligible if not any(
                all(a <= b for a, b in zip(objective(other), objective(row), strict=True))
                and any(a < b for a, b in zip(objective(other), objective(row), strict=True))
                for other in eligible
            )
        ]
        assert result.total_nondominated == len(oracle)
        assert [entry.candidate.id for entry in result.pareto] == [
            row[0] for row in sorted(oracle, key=keys["best_value"])[:20]
        ]


def test_frontier_caps_output_and_reports_total():
    target = point(6)
    req = request_model(workplace(at=target, limit=80))
    homes = [home(str(index), 4000 - index * 20, point(index / 10)) for index in range(29)]
    table = {(room.point, target): route(10 + index) for index, room in enumerate(homes)}
    result = optimize_rents(req, city_config(), homes, TablePlanner(table), [target])
    response = render_optimize(req, result, release_metadata(req, None, None, None), debug=False)
    assert response.pareto.truncated
    assert response.pareto.total_nondominated == 29
    assert len(response.pareto.items) == 20
