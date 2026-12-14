"""Extract only named public workplace POIs and ordered subway stops for the local demo."""

import json
import re
from pathlib import Path

import osmium

from backend.app.config.city_config import CityConfigRegistry
from backend.app.services.geo import Point
from backend.scripts.build_metro_graph import chinese_name, line_id, read_extracts, select_city_inputs

CONFIG = Path("config/city_demo.json")
ROOT = Path("data/local/wp4b/demo")


def places(path, cfg):
    proc = (
        osmium.FileProcessor(path)
        .with_areas()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.AREA | osmium.osm.NODE))
    )
    for item in proc:
        tags = item.tags
        if not tags.get("name") and not tags.get("name:zh"):
            continue
        kind = None
        for field, values in (
            ("amenity", {"university", "hospital", "college", "research_institute"}),
            ("shop", {"mall"}),
            ("office", {"company", "government", "it", "research", "educational_institution"}),
            ("building", {"office", "commercial", "university", "hospital"}),
            ("landuse", {"industrial", "commercial", "education", "university"}),
        ):
            value = tags.get(field)
            if value in values:
                kind = value
                break
        if not kind:
            continue
        name = chinese_name(tags).strip()
        if not 2 <= len(name) <= 64 or re.search(r"\d{7}|@|https?://", name):
            continue
        if item.is_node():
            if not item.location.valid():
                continue
            point = Point(lat=item.location.lat, lng=item.location.lon)
            osm = "node/" + str(item.id)
        else:
            ring = max(
                ([x.location for x in k if x.location.valid()] for k in item.outer_rings()),
                key=len,
                default=[],
            )
            if len(ring) < 4:
                continue
            point = Point(
                lat=(max(v.lat for v in ring) + min(v.lat for v in ring)) / 2,
                lng=(max(v.lon for v in ring) + min(v.lon for v in ring)) / 2,
            )
            osm = ("way/" if item.from_way() else "relation/") + str(item.orig_id())
        if cfg.contains_point(point):
            yield dict(name=name, kind=kind, osm=osm, lat=round(point.lat, 6), lng=round(point.lng, 6))


def main():
    config = json.loads(CONFIG.read_text(encoding="utf8"))
    ROOT.mkdir(parents=True, exist_ok=True)
    registry = CityConfigRegistry.load()
    routes, stops = read_extracts([Path(p) for p in config["extracts"]])
    for city, options in config["cities"].items():
        cfg = registry[city]
        selected, _ = select_city_inputs(cfg, routes, stops)
        lines = []
        for route in sorted(selected, key=lambda r: r.relation_id):
            sequence = []
            for key in route.stops:
                s = stops.get(key)
                if not s or not s.name or not cfg.contains_point(s.point):
                    sequence.append(None)  # keep gaps, never bridge missing stops
                    continue
                sequence.append(dict(name=s.name, lat=s.point.lat, lng=s.point.lng, osm=f"{key[0]}:{key[1]}"))
            lines.append(
                dict(
                    pattern=route.relation_id,
                    line=line_id(route),
                    name=route.name,
                    direction=route.direction_id,
                    loop=route.roundtrip,
                    stops=sequence,
                )
            )
        (ROOT / f"{city}-lines.json").write_text(json.dumps(lines, ensure_ascii=False), encoding="utf8")
        print(city, "OSM subway relations", len(lines), flush=True)
    for city, options in config["cities"].items():
        data = list(places(Path(options["poi_extract"]), registry[city]))
        (ROOT / f"{city}-poi.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
        print(city, "public places", len(data), flush=True)


if __name__ == "__main__":
    main()
