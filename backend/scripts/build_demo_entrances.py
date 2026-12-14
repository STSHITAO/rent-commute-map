"""Attach local OSM subway entrance points to stop areas without geocoding."""

import json
from collections import Counter

import osmium

from backend.app.config.city_config import CityConfigRegistry
from backend.app.services.geo import Point

from .build_city_demo import CONFIG, ROOT
from .build_metro_graph import chinese_name, station_name


def entrances(path, cfg):
    areas = {}
    for rel in osmium.FileProcessor(path, osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("public_transport", "stop_area"))
    ):
        name = station_name(chinese_name(rel.tags))
        if name:
            for member in rel.members:
                if member.type == "n":
                    areas.setdefault(member.ref, name)
    for node in osmium.FileProcessor(path, osmium.osm.NODE).with_filter(
        osmium.filter.TagFilter(("railway", "subway_entrance"))
    ):
        if (
            not node.location.valid()
            or node.tags.get("access") in ("private", "no")
            or node.tags.get("construction")
        ):
            continue
        p = Point(lat=node.location.lat, lng=node.location.lon)
        if cfg.contains_point(p):
            yield dict(
                node=node.id,
                name=chinese_name(node.tags),
                area=areas.get(node.id),
                ref=node.tags.get("ref"),
                lat=p.lat,
                lng=p.lng,
                entrance=node.tags.get("entrance"),
                exit=node.tags.get("exit"),
            )


def main():
    config = json.loads(CONFIG.read_text(encoding="utf8"))
    registry = CityConfigRegistry.load()
    for city, options in config["cities"].items():
        data = list(entrances(options["poi_extract"], registry[city]))
        (ROOT / f"{city}-entrances.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
        print(
            city,
            len(data),
            sum(bool(x["area"]) for x in data),
            Counter(x["entrance"] for x in data),
            list(x for x in data if x["area"])[:1],
            data[:2],
        )


if __name__ == "__main__":
    main()
