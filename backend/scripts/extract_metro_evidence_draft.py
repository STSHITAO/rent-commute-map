"""Prepare local OSM metro evidence for manual approval and finalize reviewed rows."""

import argparse
import re
from collections import defaultdict
from itertools import combinations
from math import isfinite
from pathlib import Path

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.services.geo import Point, distance_km, distances_km
from backend.scripts.build_metro_graph import (
    ROOT, _stop_id, latest_extract, line_id, read_extracts, read_json, select_city_inputs, station_name, write_artifact,
)


def extract_draft(config, routes, raw_stops):
    routes, stops = select_city_inputs(config, routes, raw_stops)
    ids = sorted(stops)
    groups_by_name = defaultdict(list)
    lines = defaultdict(set)
    markers = {"enabled": True, "needs_review": True, "evidence_id": None}
    scopes = {}
    for route in sorted(routes, key=lambda item: item.relation_id):
        scopes[route.relation_id] = {
            **markers, "fare_scope_id": None, "line": line_id(route), "route_name": route.name,
            "direction": route.direction_id, "operator": route.operator,
        }
        for key in map(_stop_id, route.stops):
            if key in stops:
                lines[key].add(line_id(route))
    names = {key: station_name(stops[key].name) for key in ids}
    for key in ids:
        for group in groups_by_name[names[key]]:
            if all(distance_km(stops[key].point, stops[member].point) * 1000 <= config.metro_build.station_merge_max_m
                   for member in group):
                group.append(key)
                break
        else:
            groups_by_name[names[key]].append([key])
    groups = [
        {**markers, "station_id": f"osm-station-{members[0].replace(':', '-')}",
         "name": stops[members[0]].name, "stop_ids": members}
        for groups in groups_by_name.values() for members in groups
        if len(members) > 1 or len(lines[members[0]]) > 1
    ]
    far, transfers = [], []
    walk_factor = config.access.detour_factor * 60 / config.access.walk_speed_kmh
    for index, first in enumerate(ids):
        others = ids[index + 1:]
        distances = distances_km(stops[first].point, [stops[key].point for key in others])
        for second, distance in zip(others, distances, strict=True):
            meters = float(distance * 1000)
            if names[first] == names[second] and meters > config.metro_build.station_merge_max_m:
                far.append({"name": stops[first].name, "stop_ids": [first, second], "distance_m": round(meters, 2)})
            elif meters <= config.metro_build.transfer_max_m and len(lines[first] | lines[second]) > 1:
                transfers.append({
                    **markers, "from_stop_id": first, "to_stop_id": second, "bidirectional": True,
                    "distance_m": round(meters, 2), "walk_minutes": round(float(distance) * walk_factor, 4),
                    "wait_minutes": config.metro_build.initial_wait_minutes,
                })
    return {
        "draft_schema_version": 1, "city": config.city_id,
        "stops": {key: {"name": stops[key].name, "point": {"lat": stops[key].point.lat, "lng": stops[key].point.lng}}
                  for key in ids},
        "station_groups": groups, "transfers": transfers, "fare_scopes": scopes, "distant_same_name": far,
    }


def _approved(row):
    enabled = row.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("Each draft row must explicitly specify enabled")
    if not enabled:
        return False
    evidence = row.get("evidence_id")
    if row.get("needs_review") is not False or not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("Enabled evidence requires needs_review=false and a nonempty evidence_id")
    return True


def _durations(row, *, optional=False):
    values = [row.get(field) for field in ("walk_minutes", "wait_minutes")]
    if optional and values == [None, None]:
        return {}
    if any(type(item) not in (int, float) or not isfinite(item) or item < 0 for item in values) or sum(values) <= 0:
        raise ValueError("Transfer durations must be nonnegative and sum to a positive number")
    return dict(zip(("walk_minutes", "wait_minutes"), values, strict=True))


def finalize(config, draft):
    if draft.get("draft_schema_version") != 1 or draft.get("city") != config.city_id:
        raise ValueError("Expected a draft for the configured city")
    points = {key: Point(**row["point"]) for key, row in draft["stops"].items()}
    names = {key: station_name(row["name"]) for key, row in draft["stops"].items()}
    if not all(re.fullmatch(r"[nw]:[1-9][0-9]*", key) and config.contains_point(point) for key, point in points.items()):
        raise ValueError("Draft contains an invalid or out-of-area OSM stop")

    def check_pair(left, right, maximum):
        distance = distance_km(points[left], points[right]) * 1000
        if distance > maximum or (names[left] == names[right] and distance > config.metro_build.station_merge_max_m):
            raise ValueError("Reviewed stops exceed the configured distance limit")

    groups, transfers, scopes, scope_evidence = [], [], {}, {}
    stop_members, station_ids, links = set(), set(), set()
    for row in draft["station_groups"]:
        if not _approved(row):
            continue
        members = row["stop_ids"]
        key, name = row["station_id"], row["name"]
        if (not key.strip() or not name.strip() or not members or set(members) - points.keys()
                or len(set(members)) != len(members) or key in station_ids or stop_members.intersection(members)):
            raise ValueError("Invalid or overlapping station group")
        durations = _durations(row, optional=True)
        maximum = min(config.metro_build.station_merge_max_m, config.metro_build.transfer_max_m) if durations else config.metro_build.station_merge_max_m
        for left, right in combinations(members, 2):
            check_pair(left, right, maximum)
        station_ids.add(key)
        stop_members.update(members)
        groups.append({"station_id": key, "name": name, "stop_ids": members, "evidence_id": row["evidence_id"].strip(), **durations})
    for row in draft["transfers"]:
        if not _approved(row):
            continue
        left, right, both = row["from_stop_id"], row["to_stop_id"], row["bidirectional"]
        if type(both) is not bool or left == right:
            raise ValueError("Transfer needs distinct stops and explicit direction")
        check_pair(left, right, config.metro_build.transfer_max_m)
        directions = {(left, right), (right, left)} if both else {(left, right)}
        if links.intersection(directions):
            raise ValueError("Duplicate directed transfer")
        links.update(directions)
        transfers.append({
            "from_stop_id": left, "to_stop_id": right, "bidirectional": both,
            "evidence_id": row["evidence_id"].strip(), **_durations(row),
        })
    for relation, row in draft["fare_scopes"].items():
        if not _approved(row):
            continue
        scope = row.get("fare_scope_id")
        if not re.fullmatch(r"[1-9][0-9]*", relation) or not isinstance(scope, str) or not scope.strip():
            raise ValueError("Reviewed fare scope must name a relation and fare scope")
        scopes[relation], scope_evidence[relation] = scope.strip(), row["evidence_id"].strip()
    return {
        "schema_version": 1, "city": config.city_id, "station_groups": groups, "transfers": transfers,
        "fare_scopes": scopes, "fare_scope_evidence_ids": scope_evidence,
    }


def review_markdown(draft):
    lines = ["# 地铁证据审核单", "", "## 远距同名站警示", ""]
    lines.extend(
        f"- {row['name']}（{' / '.join(row['stop_ids'])}）相距 {row['distance_m']:.2f} 米，已排除换乘候选。"
        for row in draft["distant_same_name"]
    )
    if not draft["distant_same_name"]:
        lines.append("本批未发现远距同名站。")
    lines += ["", "## 待审核清单", "",
              f"物理站候选 {len(draft['station_groups'])} 组，换乘候选 {len(draft['transfers'])} 条，线路关系 {len(draft['fare_scopes'])} 条。",
              "逐项核对实际设施和官方计费范围。启用项填写证据 ID 并将 needs_review 设为 false，其他项设为 disabled（enabled 为 false）。", ""]
    for relation, row in draft["fare_scopes"].items():
        lines.append(f"- OSM {relation} · {row['line']} · {row['route_name']} · {row['direction']} · {row['operator']}")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    draft = modes.add_parser("draft")
    draft.add_argument("--input", nargs="+", type=Path)
    draft.add_argument("--source-dir", type=Path, default=ROOT / "data" / "valhalla")
    draft.add_argument("--review", type=Path, required=True)
    approved = modes.add_parser("finalize")
    approved.add_argument("--input", type=Path, required=True)
    for mode in (draft, approved):
        mode.add_argument("--city", required=True)
        mode.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
        mode.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    config = CityConfigRegistry.load(args.config_dir)[args.city]
    try:
        if args.mode == "finalize":
            if args.input.resolve() == args.output.resolve():
                raise ValueError("Preserve the reviewed draft separately from finalized evidence")
            result = finalize(config, read_json(args.input))
        else:
            paths = args.input or [latest_extract(args.source_dir, prefix) for prefix in config.metro_build.extract_ids]
            if args.output.resolve() == args.review.resolve() or any(path.resolve() in (args.output.resolve(), args.review.resolve()) for path in paths):
                raise ValueError("Review and output paths must differ from the local OSM inputs and each other")
            result = extract_draft(config, *read_extracts(paths))
            args.review.parent.mkdir(parents=True, exist_ok=True)
            args.review.write_text(review_markdown(result), encoding="utf-8")
        write_artifact(args.output, result)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
