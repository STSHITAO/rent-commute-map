"""Build named WGS84 landmarks for the offline browser preview.

Run at repository root after build_demo_entrances. Uses only local OpenStreetMap
extracts (© OpenStreetMap contributors, ODbL 1.0) and exports no address fields.
"""

import argparse
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import osmium

from backend.app.config.city_config import CityConfigRegistry
from backend.app.services.geo import Point, distance_km
from backend.scripts.build_metro_graph import chinese_name

DEMO = Path("data/local/wp4b/demo")
SCHOOL = {"university", "college", "school"}
KINDS = {
    "amenity": {
        "university": "高校",
        "college": "高校",
        "school": "学校",
        "hospital": "医院",
        "research_institute": "科研机构",
        "bus_station": "客运站",
        "arts_centre": "文化场馆",
        "theatre": "文化场馆",
        "library": "文化场馆",
        "townhall": "公共设施",
        "courthouse": "公共设施",
        "community_centre": "公共设施",
        "exhibition_centre": "会展中心",
        "conference_centre": "会展中心",
    },
    "shop": {"mall": "商场", "department_store": "商场", "shopping_centre": "商场"},
    "highway": {"bus_stop": "公交站"},
    "leisure": {"park": "公园", "stadium": "体育场馆", "sports_centre": "体育场馆"},
    "tourism": {"museum": "文化场馆", "gallery": "文化场馆", "theme_park": "公园"},
    "aeroway": {"terminal": "机场"},
    "office": {
        "company": "办公楼",
        "it": "办公楼",
        "government": "公共设施",
        "research": "科研机构",
        "educational_institution": "学校",
    },
    "building": {
        "office": "办公楼",
        "commercial": "商办楼",
        "hospital": "医院",
        "university": "教学楼",
        "college": "教学楼",
        "school": "教学楼",
        "train_station": "车站",
        "government": "公共设施",
        "public": "公共设施",
    },
    "landuse": {
        "commercial": "商办区",
        "industrial": "园区",
        "education": "学校",
        "university": "高校",
        "retail": "商圈",
    },
}
PARK = re.compile("产业园|科技园|软件园|工业园|创意园|研发园|创业园|开发区|科创园|商务园|孵化器|创新园")
WORK = re.compile("大厦|写字楼|商务楼|商务中心|办公楼|总部基地|科创中心|研发中心|金融中心|科技中心")
REJECT = re.compile(
    r"[<>@;]|ht{2}ps?:|电话|联系|微信|手机|私宅|单元|住宅|家属院|公寓|宿舍|小区|幼儿园|"
    r"拟建|规划中|在建|已拆|军事|军区|部队|军队|监狱|临时站|招呼站|棋牌室|营区|军事学院|军校|解放军|"
    r"^[第一二三四五六七八九十百东西南北正新老大主副\d A-Za-z()&-]*(?:门|教学楼|食堂|区|楼|口|号|座|栋|站台|幢|懂|号楼|出口|入口|号门)$|"
    r"^(?:小学|中学|住院楼|游泳馆|校医院|体育中心|门卫|综合楼|绿地|会议中心|实验楼|菜场|车库|门诊楼)$|"
    r"^(?:小卖部|食堂|图书馆|办公楼|行政楼|大楼|医院|学校|地铁站|车站|公交站|教学楼|体育馆|无名|厂房|体育场|公园|停车场)$"
)


def clean(raw):
    name = " ".join(unicodedata.normalize("NFKC", raw or "").split())
    if not 2 <= len(name) <= 55 or not re.search(r"[\u4e00-\u9fff]", name):
        return ""
    if REJECT.search(name) or len(re.sub(r"\D", "", name)) >= 7:
        return ""
    return name


def kind_of(tags, name):
    if tags.get("building") in ("apartments", "house", "residential", "dormitory", "construction"):
        return None
    if (
        tags.get("construction")
        or tags.get("disused") == "yes"
        or tags.get("landuse") in ("residential", "military")
    ):
        return None
    for field, codes in KINDS.items():
        kind = codes.get(tags.get(field))
        if kind:
            if kind in ("办公楼", "商办楼", "商办区", "园区") and PARK.search(name):
                return "园区"
            if kind == "客运站" and not re.search("车站|客运|长途|枢纽", name):
                return "公交站"
            if kind in ("高校", "教学楼") and name.endswith(("小学", "中学")):
                return "学校"
            if kind in ("高校", "教学楼") and name.endswith("有限公司"):
                return "办公楼"
            return kind
    if tags.get("building") or tags.get("office"):
        if PARK.search(name):
            return "园区"
        if WORK.search(name):
            return "办公楼"
        if name.endswith(("大学", "学院")):
            return "高校"
        if name.endswith(("中学", "小学", "学校")):
            return "学校"
        if name.endswith(("人民医院", "附属医院", "中医院")):
            return "医院"
    return None


def center(item):
    if item.is_node():
        if item.location.valid():
            return Point(lat=item.location.lat, lng=item.location.lon)
    else:
        ring = max(item.outer_rings(), key=len, default=None)
        if ring and len(ring) > 3:
            nodes = [n.location for n in ring if n.location.valid()]
            if nodes:
                return Point(
                    lat=(max(p.lat for p in nodes) + min(p.lat for p in nodes)) / 2,
                    lng=(max(p.lon for p in nodes) + min(p.lon for p in nodes)) / 2,
                )
    return None


class Boundary:
    """Ray crossing parity over all rings, indexed in 0.01-degree latitude strips."""

    def __init__(self, area):
        self.edges = defaultdict(list)
        for shell in area.outer_rings():
            for ring in (shell, *area.inner_rings(shell)):
                previous = None
                for n in ring:
                    p = Point(lat=n.location.lat, lng=n.location.lon)
                    if previous and previous.lat != p.lat:
                        lo, hi = sorted((previous, p), key=lambda pt: pt.lat)
                        for j in range(int(lo.lat * 100), int(hi.lat * 100) + 1):
                            self.edges[j].append((lo, hi))
                    previous = p

    def contains(self, p):
        crossings = 0
        for lo, hi in self.edges.get(int(p.lat * 100), ()):
            if lo.lat <= p.lat < hi.lat:
                ratio = (p.lat - lo.lat) / (hi.lat - lo.lat)
                crossings += p.lng < lo.lng + ratio * (hi.lng - lo.lng)
        return crossings % 2 == 1


def entrances(rows):
    for row in rows:
        area = clean(row.get("area"))
        ref = row.get("ref", "")
        if not ref and (match := re.search(r"#([A-Z0-9]+)$", row.get("name") or "")):
            ref = match.group(1)
        if area and re.fullmatch(r"[A-Za-z\d-]{1,6}", ref or ""):
            name = f"{area}地铁站{ref}号口"
            if clean(name):
                yield name, "地铁口", Point(lat=row["lat"], lng=row["lng"])


def build(path, cfg, exits):
    keys = list(KINDS) + ["boundary", "barrier", "entrance"]
    objects = (
        osmium.FileProcessor(path)
        .with_areas()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.AREA | osmium.osm.NODE))
        .with_filter(osmium.filter.KeyFilter(*keys))
    )
    boundary = None
    rows = list(entrances(exits))
    gates = {}
    schools = {}
    for obj in objects:
        tags = obj.tags
        if obj.is_node() and (tags.get("barrier") in ("gate", "lift_gate") or tags.get("entrance") == "main"):
            p = center(obj)
            if p and cfg.contains_point(p) and tags.get("access") not in ("private", "no"):
                gates[obj.id] = p, chinese_name(tags)
        if not (tags.get("name") or tags.get("name:zh")):
            continue
        name = clean(chinese_name(tags))
        if not name:
            continue
        if tags.get("boundary") == "administrative":
            if obj.is_area() and not obj.from_way() and name == cfg.display_name + "市":
                boundary = Boundary(obj)
            continue
        kind = kind_of(tags, name)
        if not kind:
            continue
        p = center(obj)
        if not p or not cfg.contains_point(p):
            continue
        rows.append((name, kind, p))
        if obj.is_area() and tags.get("amenity") in SCHOOL:
            for ring in obj.outer_rings():
                for n in ring:
                    if n.ref in gates:
                        schools.setdefault(n.ref, set()).add(name)
    if not boundary:
        raise ValueError(f"No complete administrative polygon for {cfg.display_name}")
    for key, names in schools.items():
        if len(names) != 1:
            continue
        p, gate = gates[key]
        name = next(iter(names))
        label = gate if gate and name.split("(")[0] in gate else name + (gate or "校门")
        if label == name:
            label += "校门"
        if label := clean(label):
            rows.append((label, "校园出入口", p))
    taken = defaultdict(list)
    for name, kind, p in rows:
        if not cfg.contains_point(p) or not boundary.contains(p):
            continue
        group = taken[name.casefold().replace(" ", "")]
        radius = {"地铁口": 0.08, "校园出入口": 0.04, "公交站": 0.13}.get(kind, 0.09)
        if any(distance_km(p, other) < radius for other in group):
            continue
        group.append(p)
        yield {"name": name, "lat": round(p.lat, 6), "lng": round(p.lng, 6), "type": kind}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city")
    parser.add_argument("--out", type=Path, default=DEMO / "web-map")
    opts = parser.parse_args()
    config = json.loads(Path("config/city_demo.json").read_text(encoding="utf8"))
    registry = CityConfigRegistry.load()
    opts.out.mkdir(parents=True, exist_ok=True)
    for city, spec in config["cities"].items():
        if opts.city and city != opts.city:
            continue
        exits = json.loads((DEMO / f"{city}-entrances.json").read_text(encoding="utf8"))
        rows = list(build(spec["poi_extract"], registry[city], exits))
        path = opts.out / f"near-{city}.json"
        path.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
        print(city, len(rows), path.stat().st_size, Counter(row["type"] for row in rows), flush=True)


if __name__ == "__main__":
    main()
