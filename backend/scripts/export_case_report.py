"""Export four repeatable metro optimization cases as Leaflet HTML and Markdown."""

import argparse
import html
import json
from pathlib import Path

import h3
import numpy as np
from fastapi.testclient import TestClient

from backend.app.db.rent_store import RentStore
from backend.app.engine.metro_provider import MetroNetwork
from backend.app.main import DATA_DIR, create_app
from backend.app.services.geo import Point, distances_km

ROOT = Path(__file__).resolve().parents[2]
CASES = (
    ("shanghai-lujiazui-caohejing", "shanghai", "上海 · 陆家嘴 × 漕河泾开发区", "陆家嘴", "漕河泾开发区", 7500),
    ("shanghai-renminguangchang-zhangjiang", "shanghai", "上海 · 人民广场 × 张江高科", "人民广场", "张江高科", 7000),
    ("nanjing-xinjiekou-ruanjiandadao", "nanjing", "南京 · 新街口 × 软件大道", "新街口", "软件大道", 4500),
    ("nanjing-yuantong-xianlin", "nanjing", "南京 · 元通 × 仙林中心", "元通", "仙林中心", 4200),
)
CATEGORIES = (
    ("lowest_rent", "租金最低"), ("shortest_commute", "通勤最短"),
    ("most_balanced", "通勤最均衡"), ("best_value", "广义成本最低"),
)
METHOD = (
    "租金取本地演示库的统计值，来源层级在标题中标明。通勤为地铁矩阵的静态估算。"
    "每人单程上限 60 分钟，两人合计上限 90 分钟，时间价值均为 40 元/小时。"
    "票价保持未知，综合成本最低暂不可用。"
)


def _workplace(network: MetroNetwork, name: str) -> dict:
    point = network.points[network.names.index(name)]
    return {
        "name": name, "longitude": point.lng, "latitude": point.lat,
        "max_commute_minutes": 60, "time_value_yuan_per_hour": 40,
    }


def _money(amount: float, *, signed: bool = False) -> str:
    return (f"{amount:+,.2f}" if signed else f"{amount:,.2f}").rstrip("0").rstrip(".")


def _comparison_rows(result: dict) -> list[list[str]]:
    baseline = result["baseline_monthly_rent"]
    rows = [[
        "几何中点基准", "中点周边同户型样本", _money(baseline) if baseline is not None else "—", "—", "—", "—",
    ]]
    for key, label in CATEGORIES:
        recommendation = result[key]
        if recommendation is None:
            reason = "综合成本暂不可用" if key == "best_value" else "无满足约束的小区"
            rows.append([label, reason, "—", "—", "—", "—"])
            continue
        community = recommendation["community"]
        commute = [entry["commute_minutes"] for entry in recommendation["commutes"]]
        rows.append([
            label, community["name"], _money(community["monthly_rent"]),
            _money(baseline - community["monthly_rent"], signed=True) if baseline is not None else "—",
            " / ".join(f"{value:.1f}" for value in commute),
            f"{recommendation['total_commute_minutes']:.1f}",
        ])
    return rows


HEADERS = ["方案", "小区或位置", "月租（元）", "月省租金（元）", "单程通勤 A / B（分钟）", "合计（分钟）"]


def _markdown(title, budget, result, rows):
    header = " | ".join(HEADERS)
    divider = " | ".join(["---"] * len(HEADERS))
    lines = [" | ".join(row) for row in rows]
    all_rows = "\n".join(f"| {line} |" for line in (header, divider, *lines))
    return (
        f"# {title}\n\n"
        f"两居月租预算 **{budget:,} 元**。快照月份 **{result['snapshot_month']}**。\n\n"
        f"{METHOD}\n\n{all_rows}\n\n"
        f"地图展示 {len(result['coarse_heatmap'])} 个租金网格。"
        "理论基准仅比较租金，取中点周边同户型小区参考租金的中位数。\n"
    )


def _map_data(result, workplaces, rows):
    return {
        "workplaces": [[point["latitude"], point["longitude"], point["name"]] for point in workplaces],
        "midpoint": [result["midpoint"]["latitude"], result["midpoint"]["longitude"], rows[0][2]],
        # Use the WGS-84 H3 boundary for OSM instead of GCJ-02 API display points.
        "cells": [{
            "id": row["h3_cell"], "boundary": h3.cell_to_boundary(row["h3_cell"]),
            "rent": row["rent_median"], "saving": row["monthly_rent_savings"],
            "total": row["total_commute_minutes"], "feasible": row["feasible"],
        } for row in result["coarse_heatmap"]],
        "recommendations": [{
            "point": [choice["community"]["latitude"], choice["community"]["longitude"]],
            "name": choice["community"]["name"], "label": label, "row": row,
        } for (key, label), row in zip(CATEGORIES, rows[1:], strict=True) if (choice := result[key])],
    }


def _html(title, budget, result, workplaces, rows):
    safe_title = html.escape(title)
    table_head = "".join(f"<th scope='col'>{html.escape(title)}</th>" for title in HEADERS)
    table_rows = "".join(
        "<tr>" + "".join(f"<td>{html.escape(value)}</td>" for value in row) + "</tr>" for row in rows
    )
    data = json.dumps(_map_data(result, workplaces, rows), ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_title}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
 integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<style>
body {{ background:#f3f5f2; color:#1b2a23; font:15px/1.55 system-ui,sans-serif; margin:0; }}
main {{ max-width:1200px; margin:auto; padding:26px clamp(16px,4vw,48px) 52px; }}
h1 {{ line-height:1.2; margin:0 0 10px; }} p {{ margin:8px 0 16px; }}
#map {{ height:clamp(360px,60vh,740px); border:1px solid #a6b4a8; border-radius:8px; background:#e4eae4; }}
div.table {{ overflow-x:auto; }} table {{ background:white; width:100%; border-collapse:collapse; }}
th,td {{ padding:9px 12px; text-align:left; border-bottom:1px solid #dde6dd; white-space:nowrap; }}
th {{ background:#dde6dd; }} .legend {{ font-size:.9em; }}
</style>
</head>
<body><main>
<h1>{safe_title}</h1>
<p>两居预算 {budget:,} 元 / 月 · {html.escape(result["snapshot_month"])} · {html.escape(result["data_tier"])}</p>
<p>{METHOD}</p>
<div id="map" aria-label="通勤与租金交互地图">加载交互地图需要连接 Leaflet 资源。通过本地 HTTP 打开可加载 OSM 底图。</div>
<p class="legend">绿色网格表示月租低于中点基准，橙色表示高于基准。虚线表示网格内未发现满足硬约束的小区。蓝色为工作地，深灰色为中点，紫色为推荐小区。</p>
<div class="table"><table><thead><tr>{table_head}</tr></thead><tbody>{table_rows}</tbody></table></div>
</main>
<script id="case-data" type="application/json">{data}</script>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
 integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<script>
if (window.L) {{
    const data = JSON.parse(document.getElementById("case-data").textContent);
    document.getElementById("map").textContent = "";
    const map = L.map("map", {{ preferCanvas:true }});
    const osm = L.tileLayer("https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
        attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        maxZoom:19
    }});
    const webPage = location.protocol === "http:" || location.protocol === "https:";
    if (webPage) osm.addTo(map);
    const grid = L.layerGroup().addTo(map);
    const markers = L.layerGroup().addTo(map);
    const popup = (text) => {{
        const Element = document.createElement("span");
        Element.style.whiteSpace = "pre-line";
        Element.textContent = text;
        return Element;
    }};
    const labelNumber = (value) => value == null ? "—" : Number(value).toLocaleString("zh-CN", {{ maximumFractionDigits:1 }});
    for (const cell of data.cells) {{
        const color = cell.saving == null ? "#59665d" : (cell.saving >= 0 ? "#1a7654" : "#a54b25");
        L.polygon(cell.boundary, {{
            weight:1, color, dashArray:cell.feasible ? null : "3 3",
            fillOpacity:Math.min(.62, .15 + Math.abs(cell.saving || 0) / 5500)
        }}).bindPopup(popup([
            cell.id, "中位租金 " + labelNumber(cell.rent) + " 元",
            "较中点省 " + labelNumber(cell.saving) + " 元",
            "合计通勤 " + labelNumber(cell.total) + " 分钟",
            cell.feasible ? "满足约束" : "未满足约束"
        ].join("\\n"))).addTo(grid);
    }}
    const points = [];
    const marker = (point, color, description) => {{
        points.push(point);
        L.circleMarker(point, {{ radius:8, color:"white", weight:2, fillColor:color, fillOpacity:1 }})
            .bindPopup(popup(description)).addTo(markers);
    }};
    for (const [lat, lng, name] of data.workplaces) marker([lat, lng], "#225cb3", "工作地 · " + name);
    const [lat, lng, baseline] = data.midpoint;
    marker([lat, lng], "#27312f", "几何中点 · 基准月租 " + baseline + " 元");
    const recommendations = new Map();
    for (const item of data.recommendations) {{
        const key = item.point.join(",");
        const description = item.label + " · 月租 " + item.row[2] + " 元 · 月省 " + item.row[3] +
            " 元 · 单程 A / B " + item.row[4] + " 分钟";
        if (recommendations.has(key)) recommendations.get(key).descriptions.push(description);
        else recommendations.set(key, {{...item, descriptions:[description]}});
    }}
    for (const item of recommendations.values()) {{
        marker(item.point, "#792dc6", item.name + "\\n" + item.descriptions.join("\\n"));
    }}
    L.control.layers(webPage ? {{"OSM 底图":osm}} : {{}}, {{"H3 租金与通勤":grid,"工作地与推荐小区":markers}}).addTo(map);
    map.fitBounds(L.latLngBounds(points).pad(.23), {{ maxZoom:13 }});
}}
</script></body></html>
"""


def export_reports(data_dir: Path, output_dir: Path) -> None:
    """Regenerate the historical local demo using WP2, isolated from production."""
    output_dir.mkdir(parents=True, exist_ok=True)
    networks = {city: MetroNetwork.load(data_dir / f"metro_{city}.json") for city in ("shanghai", "nanjing")}
    store = RentStore(data_dir / "rent_map.db")
    with TestClient(create_app(data_dir, debug_allow_candidates=True)) as client:
        for slug, city, title, first, second, budget in CASES:
            network = networks[city]
            workplaces = [_workplace(network, name) for name in (first, second)]
            with store.snapshot(city, "2br") as snapshot:
                if snapshot is None:
                    raise ValueError(f"No local demo rent data for {city}; initialize the benchmark first.")
                homes, grids = snapshot.communities(), snapshot.grids()
                month, tier = snapshot.month, snapshot.data_tier
            response = client.post("/api/v1/optimize", json={
                "city": city, "layout": "2br", "mode_type": "couple", "commute_mode": "metro",
                "workplaces": [{
                    "workplace_id": key, "name": work["name"], "lat": work["latitude"], "lng": work["longitude"],
                    "coord_type": "wgs84", "max_commute_minutes": work["max_commute_minutes"],
                    "time_value_yuan_per_hour": work["time_value_yuan_per_hour"],
                } for key, work in zip(("A", "B"), workplaces, strict=True)],
                "max_monthly_rent": budget, "max_total_commute_minutes": 90,
                "candidates": [{
                    "id": row["community_id"], "name": row["name"], "district": row["district"],
                    "lat": row["lat"], "lng": row["lng"], "coord_type": "wgs84", "rent_median": row["rent_median"],
                } for row in homes],
            })
            response.raise_for_status()
            evaluated = response.json()
            midpoint = Point(
                lat=sum(work["latitude"] for work in workplaces) / 2,
                lng=sum(work["longitude"] for work in workplaces) / 2,
            )
            distances = distances_km(midpoint, [Point(lat=row["lat"], lng=row["lng"]) for row in homes])
            baseline = None
            for radius in (1, 3):
                near = [row["rent_median"] for row, distance in zip(homes, distances, strict=True) if distance <= radius]
                if len(near) >= 3:
                    baseline = float(np.median(near))
                    break
            feasible = set(evaluated["feasible_h3_cells"])
            result = {
                "baseline_monthly_rent": baseline, "snapshot_month": month, "data_tier": tier,
                "midpoint": {"latitude": midpoint.lat, "longitude": midpoint.lng},
                "coarse_heatmap": [{
                    **row, "monthly_rent_savings": None if baseline is None else baseline - row["rent_median"],
                    "total_commute_minutes": None, "feasible": row["h3_cell"] in feasible,
                } for row in grids],
            }
            for key, _ in CATEGORIES:
                scheme = evaluated["schemes"][key]
                result[key] = None if scheme is None else {
                    "community": {
                        "name": scheme["community"]["name"], "monthly_rent": scheme["community"]["rent_median"],
                        "latitude": scheme["community"]["point"]["lat"], "longitude": scheme["community"]["point"]["lng"],
                    },
                    "commutes": [
                        {"commute_minutes": commute["one_way_minutes"]} for commute in scheme["commute_by_workplace"]
                    ],
                    "total_commute_minutes": scheme["total_commute_minutes"],
                }
            rows = _comparison_rows(result)
            markdown = _markdown(title, budget, result, rows)
            (output_dir / f"{slug}.md").write_text(markdown, encoding="utf-8")
            (output_dir / f"{slug}.html").write_text(
                _html(title, budget, result, workplaces, rows), encoding="utf-8",
            )
            print(markdown, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "docs" / "reports")
    args = parser.parse_args()
    export_reports(args.data_dir, args.output_dir)


if __name__ == "__main__":
    main()
