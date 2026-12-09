from dataclasses import asdict

import pytest

from backend.scripts.validate_metro_truth import evaluate_truth
from backend.tests.wp2_fixtures import CITY, TablePlanner, city_config, point, route
from backend.tests.wp3_fixtures import minimal_topology, network_from_data
from backend.app.engine.metro_provider import MetroProvider


def truth_fixture(error_profile, *, missing=None):
    destination = point(9)
    cases, estimates = [], {}
    for index, error in enumerate(error_profile):
        home = point(index / 100)
        cases.append({
            "case_id": str(index), "source_id": "offline-truth-fixture",
            "home": asdict(home), "workplace": asdict(destination), "observed_minutes": 30,
        })
        if index != missing:
            estimates[home, destination] = route(30 + error)
    evidence = {"schema_version": 1, "city": CITY, "version": "truth-fixture", "cases": cases}
    return TablePlanner(estimates), evidence


@pytest.mark.parametrize(
    "errors,expected,mae,p90",
    [([5] * 100, True, 5, 5), ([0] * 89 + [10] * 11, True, 1.1, 10),
     ([4] * 89 + [11] * 11, False, 4.77, 11),
     ([6] * 100, False, 6, 6), ([1] * 99, False, 1, 1)],
)
def test_metro_truth_gates_mae_p90_and_at_least_100_independent_cases(errors, expected, mae, p90):
    planner, evidence = truth_fixture(errors)
    report = evaluate_truth(city_config(), planner, evidence, "m3")
    assert report.mae_minutes == pytest.approx(mae)
    assert report.p90_minutes == pytest.approx(p90)
    assert (report.case_count, report.evaluated_count, report.passed) == (len(errors), len(errors), expected)


def test_missing_case_blocks_acceptance_and_duplicate_pairs_rejected():
    planner, evidence = truth_fixture([1] * 101, missing=100)
    report = evaluate_truth(city_config(), planner, evidence, "m3")
    assert (report.evaluated_count, report.unevaluated_case_ids, report.passed) == (100, ["100"], False)
    evidence["cases"].append({**evidence["cases"][0], "case_id": "copy"})
    with pytest.raises(ValueError, match="independent"):
        evaluate_truth(city_config(), planner, evidence, "m3")


def test_truth_tool_evaluates_actual_provider_with_small_directed_topology(tmp_path):
    config = city_config()
    network = network_from_data(tmp_path, minimal_topology())
    entry = {"case_id": "directed-1", "source_id": "fixture", "home": asdict(point()), "workplace": asdict(point(6)),
             "observed_minutes": 10}
    report = evaluate_truth(
        config, MetroProvider(network, config), {"schema_version": 1, "city": CITY, "version": "test", "cases": [entry]},
        network.version,
    )
    assert report.evaluated_count == 1
    assert report.mae_minutes == pytest.approx(abs(network.minutes[0, 1] + 3 - 10))
