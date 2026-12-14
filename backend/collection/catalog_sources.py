"""Name, coordinate and license checks for municipal and Fang community catalogs."""

import json
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from backend.app.db.raw_store import normalize_name
from backend.app.services.geo import Coordinates, distance_km, to_wgs84
from backend.scripts.osm_districts import _position

BASE = Path("data/local/wp4b")
ROOT = BASE / "multi/geo"
DISTRICT = "鼓楼区"
CITY = "nanjing"
LICENSE = "南京市房屋租赁服务监管平台公开地图小区索引，限本地研发，未核准再分发或生产。"
FANG = "https://map.fang.com/nanjing/t3/?purpose=1"
FANG_LICENSE = "房天下南京地图公开小区图层，未发现开放数据许可，限本地研发，禁止生产及再分发。"


def read(path):
    return json.loads(path.read_bytes())


def public_name(name):
    return bool(
        isinstance(name, str)
        and 2 <= len(name) <= 64
        and not re.search(r"电话|微信|联系|\d{7}|(?:\d+|[一二三四五六七八九十]+)(室|幢|单元)|[<>@]", name)
    )


def project_fang(body, kind="zf"):
    if str(body.get("code")) != "200":
        raise ValueError("Unexpected response from community map")
    # The second map sometimes omits the district. All points must still pass the polygon check.
    layer = body["data"][kind + "list"]["loupanList"]
    markers = layer["hit"]
    result = []
    allowed = ("鼓楼", "") if kind == "esf" else ("鼓楼",)
    for marker in markers:
        if marker.get("district") not in allowed or not public_name(marker.get("projname")):
            continue
        source_id = str(marker.get("newcode"))
        if not re.fullmatch(r"[1-9][0-9]*", source_id):
            continue
        try:
            lat, lng = float(marker["y"]), float(marker["x"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 118.69 < lng < 118.83 or not 32.02 < lat < 32.15:
            continue
        market = marker.get("comarea")
        result.append(
            {
                "raw_district": marker["district"],
                "name": marker["projname"],
                "source_id": source_id,
                "market": market if public_name(market) else "",
                "lat": lat,
                "lng": lng,
            }
        )
    return result, len(markers)


def point(row):
    return to_wgs84(Coordinates(lat=row["lat"], lng=row["lng"]), row["coord_type"])


def delta(a, b):
    return 1000 * distance_km(point(a), point(b))


def markers(polygons):
    kept, excluded, identities = {}, [], {}
    sources = [
        ("fang", "fang_map", FANG_LICENSE),
        ("fang_blocks", "fang_map", FANG_LICENSE),
        ("lookup", "njzl_block", LICENSE),
    ]
    for folder, label, license_text in sources:
        for path in sorted((ROOT / folder).glob("*.json")):
            viewport = read(path)
            for marker in viewport["blocks"]:
                key = label.replace("_", "-") + "-nj-" + marker["source_id"]
                row = dict(
                    marker,
                    community_id=key,
                    source=label,
                    city=CITY,
                    district=DISTRICT,
                    aliases=[],
                    coord_type="bd09",
                    license=license_text,
                    source_url=viewport["source_url"],
                    retrieved_at=viewport["retrieved_at"],
                )
                identity = row["name"], row["lat"], row["lng"]
                if identities.setdefault(key, identity) != identity:
                    raise ValueError(f"Changed name or position for {key}")
                if _position(point(row), polygons) != "inside":
                    excluded.append(dict(row, reason="outside_or_boundary"))
                    continue
                kept.setdefault(key, row)
    return list(kept.values()), excluded


def index(rows):
    groups = defaultdict(dict)
    for row in rows:
        if row["district"] == DISTRICT:
            for label in (row["name"], *row.get("aliases", [])):
                groups[normalize_name(label)][row["community_id"]] = row
    return groups


def additions(rows, original):
    selected, rejected = [], {}
    current, historical = index(rows), index(original)
    for name, group in current.items():
        if name in historical:
            continue
        options = list(group.values())
        if len({r["source"] for r in options}) != len(options):
            rejected[name] = "duplicate_name"
        elif any(delta(a, b) > 200 for a, b in combinations(options, 2)):
            rejected[name] = "point_conflict"
        else:
            selected.append(options[0])
    return selected, rejected


def reviewed_aliases(rows, rules=()):
    """Apply supplied, evidence-backed aliases only for matching IDs and districts."""
    by_id = {r["community_id"]: r for r in rows}
    result = {}
    for raw, name, key, basis, url in rules:
        item = by_id.get(key)
        if item and item["name"] == name and item["district"] == DISTRICT:
            link = item.get("source_url") or url
            result[raw] = dict(name=name, id=key, basis=basis, links=[link, url])
    return result


def project(raw, term):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Unexpected block list")
    rows = []
    for item in raw:
        if not public_name(item.get("value")) or not re.fullmatch(r"[1-9][0-9]*", str(item.get("id"))):
            continue
        try:
            lat, lng = float(item["lat"]), float(item["lng"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 118.69 < lng < 118.83 or not 32.02 < lat < 32.15:
            continue
        if normalize_name(term) not in normalize_name(item["value"]):
            continue
        rows.append({"source_id": str(item["id"]), "name": item["value"], "lat": lat, "lng": lng})
    return rows
