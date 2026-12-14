"""Export redacted, offline case reports from a pinned immutable release."""

import argparse
import html
import json
import re
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry, _UniqueLoader
from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.main import ROOT, create_app
from backend.app.schemas.optimize import OptimizeRequest
from backend.app.services.geo import Point
from backend.scripts.build_metro_graph import read_json
from backend.scripts.import_fare_evidence import StationResolver
from backend.scripts.release_audit import open_release, protect_outputs


BANNER = "非生产验收快照"
CATEGORIES = (("lowest_rent", "租金最低"), ("shortest_commute", "通勤最短"),
              ("most_balanced", "通勤最均衡"), ("best_value", "广义成本最低"))
SEGMENTS = {"home_walk": "住宅接驳", "initial_wait": "进站候车", "ride": "乘车",
            "transfer": "换乘", "work_walk": "工作地接驳", "direct_walk": "核验直走"}
FIELDS = {"budget": "预算", "person_time": "个人通勤", "total_time": "总通勤", "home_walk": "住宅步行"}
STATUS = {"OK": "有可行方案", "NO_FEASIBLE": "无解", "INSUFFICIENT_DATA": "数据不足",
          "OUTSIDE_SERVICE_AREA": "工作地超出服务范围", "ROUTING_UNAVAILABLE": "算路不可用",
          "PARTIAL_ROUTING": "部分算路失败"}
PAYBACK = {"recoverable": "可回本", "not_recoverable": "无法回本", "insufficient_cost_data": "成本数据不足"}


def load_cases(path):
    if path.suffix.lower() in {".yaml", ".yml"}:
        items = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_UniqueLoader)
    else:
        items = read_json(path)
    if not isinstance(items, list) or not items:
        raise ValueError("Expected a nonempty array of cases")
    ids = set()
    for item in items:
        if (not isinstance(item, dict) or item.keys() != {"id", "request"} or
                not isinstance(item["id"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", item["id"])
                or not isinstance(item["request"], dict) or item["id"] in ids):
            raise ValueError("Each case needs a unique filename-safe id and an optimization request")
        ids.add(item["id"])
    return items


def build_request(case, network, aliases=None):
    body = dict(case["request"])
    workplaces = []
    resolver = StationResolver(network.stations if network else (), aliases)
    public_names = []
    for raw in body["workplaces"]:
        work = dict(raw)
        name, key = work.pop("station_name", None), work.pop("station_id", None)
        if name or key:
            if {"lat", "lng", "coord_type"} & work.keys():
                raise ValueError("Use either a public station selector or a point in each case workplace")
            station = resolver.stations[resolver.resolve(name, key)]
            point = Point(lat=station.point.lat, lng=station.point.lng)
            work.update(lat=point.lat, lng=point.lng, coord_type="wgs84")
            public_names.append(station.name)
        work["name"] = f"工作地 {work['workplace_id']}"
        workplaces.append(work)
    return OptimizeRequest.model_validate({**body, "workplaces": workplaces}).model_dump(mode="json"), public_names


def _value(value):
    if value is None:
        return "未知"
    if isinstance(value, (float, int)):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    return str(value)


def _table(title, columns, rows):
    return title, columns, rows


def _route_segments(client, request, result, network):
    cache = {}
    names = {station.station_id: station.name for station in network.stations} if network else {}
    work = {item["workplace_id"]: item for item in request["workplaces"]}
    for scheme in result["schemes"].values():
        if scheme is None:
            continue
        for commute in scheme["commute_by_workplace"]:
            key = scheme["community"]["id"], commute["workplace_id"], commute["route_id"]
            if key in cache:
                continue
            response = client.post("/api/v1/routes/metro", json={
                "city": request["city"], "release_id": result["metadata"]["release_id"], "community_id": key[0],
                "workplace": work[key[1]], "route_id": key[2], "max_home_walk_minutes": request["max_home_walk_minutes"],
            })
            if response.is_success:
                routed = response.json()
                if routed["release_id"] != result["metadata"]["release_id"] or routed["route_id"] != key[2]:
                    raise ValueError("Route response did not match the pinned case")
                cache[key] = [
                    (SEGMENTS[segment["kind"]], names.get(segment["from_station_id"], "—"),
                     names.get(segment["to_station_id"], "—"), segment["line_id"] or "—",
                     segment["direction_id"] or "—", _value(segment["minutes"]),
                     _value(segment["walk_minutes"]) if segment["kind"] == "transfer" else "—",
                     _value(segment["wait_minutes"]) if segment["kind"] == "transfer" else "—")
                    for segment in routed["segments"]
                ]
            else:
                cache[key] = [("分段暂不可用", "—", "—", "—", "—", "—", "—", "—")]
    return cache


def _case_tables(result, segments):
    tables = []
    metadata = result.get("metadata")
    if metadata:
        coverage = metadata.get("coverage") or {}
        warnings = metadata["warnings"]
        tables.append(_table("搜索与票价覆盖", ("指标", "值"), [
            ("搜索范围", "已核验路径子集" if metadata["optimality_scope"] == "verified_subset" else "已发布的核验路径"),
            ("合格小区数", metadata["eligible_count"]),
            ("覆盖站点 / 服务区运营站", f"{coverage.get('covered_stations')} / {coverage.get('eligible_stations')}"),
            ("票价及排序完整小区 / 可行小区", f"{metadata['fare_complete_count']} / {metadata['feasible_count']}"),
            ("未核验直走数", metadata["unverified_direct_walk_count"]),
            ("路由失败数", metadata["routing_failed_count"]),
            ("费用限制", "等时路线票价次序未核" if "ROUTE_FARE_TIE_INCOMPLETE" in warnings else
             "可行路线存在缺价" if "INCOMPLETE_FARE_COVERAGE" in warnings else "未触发票价警示"),
        ]))
    base = result["baseline"]
    theory, current = base["theoretical_rent"], base["current_home"]
    tables.append(_table("租金基准", ("口径", "月租（元）", "样本说明"), [
        ("理论租金", _value(theory["rent_median"] if theory else None),
         f"{theory['radius_km']} km，{theory['qualified_communities']} 个小区" if theory else "无合格样本"),
        ("当前住址", _value(current["monthly_rent"] if current else None), "当前通勤与票价按已填写数据或可用估计展示"),
    ]))
    if current:
        tables.append(_table("当前通勤基准", ("工作地", "单程（分钟）", "时间来源", "月票费（元）", "票费来源"), [
            (row["workplace_id"], _value(row["one_way_minutes"]), _value(row["time_source"]),
             _value(row["monthly_fare"]), _value(row["fare_source"])) for row in current["commutes"]
        ]))
    schemes = []
    for code, label in CATEGORIES:
        scheme = result["schemes"][code]
        if scheme is None:
            schemes.append((label, "无此方案", "—", "—", "—", "—"))
            continue
        home, cmp = scheme["community"], scheme["comparison"]
        schemes.append((label, home["name"], _value(home["rent_median"]),
                        f"{_value(home['rent_p25'])}–{_value(home['rent_p75'])}",
                        _value(scheme["total_commute_minutes"]), _value(scheme["generalized_monthly_cost"])))
        tables.append(_table(label + " · 挂牌统计", ("独立样本数", "观测开始", "观测结束", "置信等级"), [
            (_value(home["independent_sample_count"]), _value(home["observed_from"]),
             _value(home["observed_to"]), home["confidence"]),
        ]))
        tables.append(_table(label + " · 基准差额与回本", ("指标", "值"), [
            ("理论基准租金差（元/月）", _value(cmp["theoretical_rent_difference"])),
            ("当前住址租金差（元/月）", _value(cmp["actual_rent_difference"])),
            ("搬家后每月现金净节省（元）", _value(cmp["monthly_cash_net_saving"])),
            ("不可退成本（元）", _value(cmp["one_time_nonrefundable_cost"])),
            ("可退押金（元）", _value(cmp["refundable_deposit"])),
            ("回本月数", _value(cmp["payback_months"])),
            ("居住期现金净收益（元）", _value(cmp["horizon_net_cash_gain"])),
            ("回本状态", PAYBACK.get(cmp["payback_status"], "未计算")),
        ]))
        tables.append(_table(label + " · 通勤与票价",
                              ("工作地", "单程（分钟）", "单程票价（元）", "月票费（元）", "票价状态", "相比当前分钟变化"), [
            (row["workplace_id"], _value(row["one_way_minutes"]), _value(row["one_way_fare"]),
             _value(row["monthly_fare"]), row["fare_status"],
             _value(cmp["commute_changes_by_workplace"].get(row["workplace_id"])))
            for row in scheme["commute_by_workplace"]
        ]))
        for row in scheme["commute_by_workplace"]:
            tables.append(_table(label + f" · 工作地 {row['workplace_id']} 路线分段",
                                  ("分段", "起站", "讫站", "线路", "方向", "分钟", "换乘步行", "换乘候车"),
                                  segments[(home["id"], row["workplace_id"], row["route_id"])]))
    tables.insert(0, _table("推荐方案", ("方案", "小区", "月租中位数（元）", "月租 P25–P75（元）",
                                          "总通勤（分钟）", "广义月成本（元）"), schemes))
    curves = []
    for key, label in (("time_rent_curve", "单人时间换租金曲线"), ("hypothetical_time_rent_curve", "放宽上限后的假设阶梯")):
        curve = result[key]
        if curve:
            curves.append((label, [(row["threshold_minutes"], row["min_rent"]) for row in curve["steps"]]))
    for label, steps in curves:
        tables.append(_table(label, ("单程阈值（分钟）", "最低月租（元）"), [
            (_value(threshold), "无可行方案" if rent is None else _value(rent)) for threshold, rent in steps
        ]))
    if result["diagnostics"] is not None or result["status"] == "NO_FEASIBLE":
        diagnostics = (result["diagnostics"] or {}).get("alternatives", [])
        tables.append(_table("无解诊断", ("调整项", "原值", "诊断值", "新增可行数", "已验证"), [
            (FIELDS[change["field"]] + (f" {change['workplace_id']}" if change["workplace_id"] else ""),
             _value(change["old_value"]), _value(change["new_value"]), _value(row["newly_feasible_count"]),
             "是" if row["verified"] else "否") for row in diagnostics for change in row["changes"]
        ] or [("没有可单独解锁的已验证调整", "—", "—", "0", "—")]))
    return tables, curves


def _md(value):
    return html.escape(str(value), quote=False).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def render_report(title, notice, overview, tables, curves):
    markdown = ([f"> **{BANNER}**", ""] if notice else []) + [f"# {_md(title)}", "", *map(_md, overview), ""]
    panels = []
    for index, (label, headers, rows) in enumerate(tables):
        markdown.extend(["## " + _md(label), "", "| " + " | ".join(map(_md, headers)) + " |",
                         "| " + " | ".join(["---"] * len(headers)) + " |"])
        markdown.extend("| " + " | ".join(map(_md, row)) + " |" for row in rows)
        markdown.append("")
        columns = "".join(f"<th>{html.escape(col)}</th>" for col in headers)
        items = "".join("<tr>" + "".join(f"<td>{html.escape(str(cell))}</td>" for cell in row) + "</tr>" for row in rows)
        panels.append(f"<details{' open' if index == 0 else ''}><summary>{html.escape(label)}</summary>"
                      f"<table><thead><tr>{columns}</tr></thead><tbody>{items}</tbody></table></details>")
    for label, steps in curves:
        if steps:
            encoded = html.escape(json.dumps(steps, allow_nan=False), quote=True)
            panels.append(f'<section class="curve" data-steps="{encoded}"><label>{html.escape(label)}'
                          f'<input type="range" min="0" max="{len(steps)-1}" value="0"></label><output></output></section>')
    banner = f'<p role="alert" class="notice">{BANNER}</p>' if notice else ""
    safe_title = html.escape(title)
    intro = "".join("<p>" + html.escape(line) + "</p>" for line in overview)
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>{safe_title}</title><style>
body{{margin:auto;padding:1.5rem;max-width:72rem;font:16px/1.5 system-ui;color:#17282d;background:#f3f6f7}}
details,.curve{{margin:1rem 0;padding:1rem;background:white;border:1px solid #bacbd0;border-radius:6px;overflow:auto}}
summary{{font-weight:650;cursor:pointer}}table{{border-collapse:collapse;width:100%;margin-top:.8rem}}
td,th{{border-bottom:1px solid #dce5e8;padding:.5rem;text-align:left}}.notice{{background:#f7cf76;padding:1rem;font-weight:700}}
input{{width:min(100%,30rem);display:block}}output{{display:block}}
</style></head><body><main>{banner}<h1>{safe_title}</h1>{intro}{''.join(panels)}</main>
<script>
for (const block of document.querySelectorAll(".curve")) {{
  const data = JSON.parse(block.dataset.steps);
  const slider = block.querySelector("input");
  const update = () => {{
    const [minutes, rent] = data[Number(slider.value)];
    block.querySelector("output").textContent = minutes.toFixed(1) + " 分钟 · " + (rent === null ? "无可行方案" : rent.toLocaleString("zh-CN") + " 元/月");
  }};
  slider.addEventListener("input", update);
  update();
}}
</script></body></html>"""
    return "\n".join(markdown), page


def export_reports(audit, registry, cases, output_dir, *, aliases=None):
    app = create_app(data_dir=audit.directory, registry=registry, release_source=audit, clock=audit.today)
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    with TestClient(app) as client:
        for case in cases:
            city = registry[case["request"]["city"]]
            network = audit.snapshot.metro_network(city.city_id)
            request, public_places = build_request(case, network, (aliases or {}).get(city.city_id))
            response = client.post("/api/v1/optimize", json=request)
            if response.status_code not in (200, 503):
                raise ValueError("Case optimization request failed validation")
            result = response.json()
            metadata = audit.metadata(city, request["layout"], rental_type=request["rental_type"], price_type=request["price_type"])
            if result["metadata"] is not None and result["metadata"]["release_id"] != metadata["release_id"]:
                raise ValueError("Optimization response did not match the pinned case")
            notice = (audit.fixture or not audit.release_guard_passed or not audit.publication_verified
                      or not metadata["unit_accepted"]
                      or not metadata["publicly_open"] or metadata["freshness"] == "stale")
            title = city.display_name + (" · 双人通勤" if request["mode_type"] == "couple" else " · 单人通勤")
            if public_places:
                title += " · " + " × ".join(public_places)
            overview = [
                f"发布版本 {metadata['release_id']} · 租金版本 {_value(metadata['rent_version'])} · 地铁版本 {_value(metadata['metro_version'])} · 票价版本 {_value(metadata['fare_version'])}",
                f"观测日期 {_value(metadata['observed_from'])} 至 {_value(metadata['observed_to'])}",
                f"月租预算 {_value(request['max_monthly_rent'])} 元 · {STATUS.get(result['status'], result['status'])}",
            ]
            tables, curves = _case_tables(result, _route_segments(client, request, result, network))
            markdown, page = render_report(title, notice, overview, tables, curves)
            for extension, content in (("md", markdown), ("html", page)):
                target = output_dir / f"{case['id']}.{extension}"
                target.write_text(content, encoding="utf-8")
                written.append(target)
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--releases-dir", type=Path, default=ROOT / "releases")
    parser.add_argument("--release-id")
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_REGISTRY)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--aliases", type=Path, help="JSON map by city from station aliases to station IDs")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "wp4a-output" / "cases")
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    try:
        cases = load_cases(args.cases)
        protect_outputs(args.releases_dir, *(args.output_dir / f"{case['id']}.{ext}" for case in cases for ext in ("md", "html")),
                        inputs=tuple(path for path in (args.cases, args.sources, args.aliases) if path))
        registry = CityConfigRegistry.load(args.config_dir)
        audit = open_release(args.releases_dir, args.release_id, registry, SourceRegistry.load(args.sources), fixture=args.fixture)
        written = export_reports(audit, registry, cases, args.output_dir, aliases=read_json(args.aliases) if args.aliases else None)
        print(json.dumps({"release_id": audit.snapshot.release_id, "files_written": len(written)}, ensure_ascii=False))
    except (KeyError, OSError, ValueError, TypeError, LookupError, RuntimeError):
        parser.error("Case export failed. Check the pinned release, output paths and redacted case input schema.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
