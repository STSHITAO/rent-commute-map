"""Export pending residential catalog candidates from local OSM nodes and areas."""

import argparse
from pathlib import Path

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.db.raw_store import CatalogEntry
from backend.app.services.geo import Point
from backend.scripts.build_metro_graph import chinese_name, write_artifact


def _residential(tags):
    return (tags.get("landuse") == "residential" or tags.get("place") in {"neighbourhood", "quarter"}
            or tags.get("residential") not in (None, "", "no")
            or tags.get("amenity") == "residential_community")


def _candidates(paths):
    import osmium

    for path in paths:
        for obj in osmium.FileProcessor(path).with_locations().with_areas():
            if not _residential(obj.tags) or not chinese_name(obj.tags).strip():
                continue
            if obj.is_node() and obj.location.valid():
                yield "n", obj.id, obj.tags, Point(lat=obj.location.lat, lng=obj.location.lon)
            elif obj.is_area():
                shell = max(
                    ([Point(lat=node.location.lat, lng=node.location.lon) for node in ring if node.location.valid()]
                     for ring in obj.outer_rings()), key=len, default=[],
                )
                if len(shell) > 1 and shell[0] == shell[-1]:
                    shell.pop()
                if len(shell) >= 3:
                    point = Point(lat=sum(node.lat for node in shell) / len(shell), lng=sum(node.lng for node in shell) / len(shell))
                    yield "w" if obj.from_way() else "r", obj.orig_id(), obj.tags, point


def extract_communities(config, paths, catalog_version):
    items = {}
    for kind, identifier, tags, point in _candidates(paths):
        if not config.contains_point(point):
            continue
        key = f"osm-{kind}-{identifier}"
        name = chinese_name(tags).strip()
        aliases = sorted({item.strip() for item in tags.get("alt_name", "").split(";") if item.strip() and item.strip() != name})
        entry = CatalogEntry(
            community_id=key, name=name, aliases=aliases,
            district=tags.get("addr:district") or tags.get("is_in:district") or "待核验",
            subdistrict=tags.get("addr:subdistrict") or tags.get("addr:suburb") or None,
            lat=point.lat, lng=point.lng, coord_type="wgs84",
            coordinate_source=f"© OpenStreetMap contributors (ODbL) osm:{kind}:{identifier}",
            verification_status="pending", catalog_version=catalog_version,
        )
        items.setdefault(key, entry.model_dump(mode="json"))
    return [items[key] for key in sorted(items)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--input", nargs="+", required=True, type=Path)
    parser.add_argument("--catalog-version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if any(path.resolve() == args.output.resolve() for path in args.input):
        parser.error("The catalog output cannot replace an OSM input")
    try:
        config = CityConfigRegistry.load(args.config_dir)[args.city]
        write_artifact(args.output, extract_communities(config, args.input, args.catalog_version))
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
