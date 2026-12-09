from backend.scripts.export_case_report import BANNER, export_reports, load_cases
from backend.scripts.release_audit import open_release
from backend.tests.wp1_fixtures import NOW
from backend.tests.wp4a_fixtures import case, release_with_fares


def test_case_reports_are_pinned_offline_redacted_and_label_disposable_release(tmp_path, raw_store, transport):
    publisher = release_with_fares(tmp_path, raw_store, transport)
    audit = open_release(publisher.releases, "case-fixture", raw_store.cities, raw_store.sources, now=NOW)
    cases = [
        case("single", point_input=True), case("couple", mode="couple"),
        case("moving", moving={
            "current_monthly_rent": 6000,
            "current_home": {"lat": 30.001234, "lng": 120.010987, "coord_type": "wgs84"},
            "current_actual_commutes": [{"workplace_id": "A", "one_way_minutes": 40, "monthly_fare": 50}],
            "costs": {"moving_fee": 400, "agency_fee": 600, "other_nonrefundable_loss": 0},
        }),
        case("no-feasible", budget=10),
    ]
    output = tmp_path / "reports"
    files = export_reports(audit, raw_store.cities, cases, output)
    assert len(files) == 8
    for file in files:
        content = file.read_text(encoding="utf-8")
        assert "case-fixture" in content and "2026-12-03" in content
        assert BANNER in content
        assert all(part not in content for part in ("保密公司", "120.090123", "30.000123", "30.001234", "120.010987",
                                                    "https://", "http://", "gcj02_lat"))
        if file.suffix == ".md":
            assert content.startswith(f"> **{BANNER}**")
        else:
            assert 'role="alert"' in content and "<details" in content
    single = (output / "single.html").read_text(encoding="utf-8")
    assert "单人时间换租金曲线" in single and 'type="range"' in single
    assert "月租 P25–P75" in single
    couple = (output / "couple.md").read_text(encoding="utf-8")
    assert "单程票价" in couple and "月票费" in couple and "3.5" in couple and "乘车" in couple
    moving = (output / "moving.md").read_text(encoding="utf-8")
    assert "可回本" in moving and "当前通勤基准" in moving
    no_solution = (output / "no-feasible.md").read_text(encoding="utf-8")
    assert "无解诊断" in no_solution and "无解" in no_solution


def test_yaml_accepts_public_station_case_selectors(tmp_path):
    source = tmp_path / "cases.yaml"
    source.write_text("- id: demo\n  request:\n    city: example\n    workplaces:\n      - station_name: 新街口\n", encoding="utf-8")
    assert load_cases(source)[0]["request"]["workplaces"][0]["station_name"] == "新街口"
