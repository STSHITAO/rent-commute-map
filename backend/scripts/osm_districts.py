"""Attach provisional district names to a separate copy of the pending OSM catalog."""

import argparse
from collections import Counter
from pathlib import Path

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry, _ring_position
from backend.app.db.raw_store import CatalogEntry
from backend.app.db.release_files import checksum
from backend.app.services.geo import Point
from backend.scripts.build_metro_graph import chinese_name, read_json, write_artifact


def _ring(nodes):
    points = tuple(Point(lat=node.location.lat, lng=node.location.lon) for node in nodes)
    if len(set(points)) < 3 or points[0] != points[-1]:
        raise ValueError("Expected a closed district ring")
    return points


def read_districts(path, spec, *, allow_partial=False):
    import osmium

    expected = {int(key): value for key, value in spec["relations"].items()}
    if not expected or len(set(expected.values())) != len(spec["relations"]):
        raise ValueError("Provide unique district names and relation identities")
    processor = osmium.FileProcessor(path).with_areas(osmium.filter.IdFilter(list(expected)))
    processor.with_filter(osmium.filter.EntityFilter(osmium.osm.AREA))
    districts = {}
    for area in processor:
        if area.from_way() or area.orig_id() not in expected:
            continue
        key = area.orig_id()
        if (
            key in districts
            or area.tags.get("boundary") != "administrative"
            or area.tags.get("admin_level") != spec["admin_level"]
            or chinese_name(area.tags) != expected[key]
        ):
            raise ValueError(f"OSM district identity changed for relation {key}")
        polygons = []
        for outer in area.outer_rings():
            shell = _ring(outer)
            holes = [_ring(inner) for inner in area.inner_rings(outer)]
            south = min(p.lat for p in shell)
            north = max(p.lat for p in shell)
            west = min(p.lng for p in shell)
            east = max(p.lng for p in shell)
            polygons.append((south, north, west, east, shell, holes))
        if polygons:
            districts[key] = polygons
    missing = expected.keys() - districts.keys()
    if missing and not allow_partial:
        raise ValueError(f"Missing OSM district geometry for {sorted(missing)}")
    return districts


def _position(point, polygons):
    for south, north, west, east, shell, holes in polygons:
        if not (south <= point.lat <= north and west <= point.lng <= east):
            continue
        outer = _ring_position(shell, point)
        if outer == 2:
            return "boundary"
        if outer == 1:
            inner = {_ring_position(hole, point) for hole in holes}
            if 2 in inner:
                return "boundary"
            if 1 not in inner:
                return "inside"
    return None


def enrich(config, rows, spec, districts):
    if spec["city"] != config.city_id or {str(key) for key in districts} != spec["relations"].keys():
        raise ValueError("Mismatched city or district set")
    output, evidence = [], {}
    for row in rows:
        item = CatalogEntry.model_validate(row)
        point = Point(lat=item.lat, lng=item.lng)
        if (
            item.verification_status != "pending"
            or item.coord_type != "wgs84"
            or not item.community_id.startswith("osm-")
            or "OpenStreetMap" not in item.coordinate_source
            or item.community_id in evidence
            or not config.contains_point(point)
        ):
            raise ValueError("Expected unique pending OSM WGS-84 candidates in the configured city area")
        matches = {
            str(key): pos for key, polygons in districts.items() if (pos := _position(point, polygons))
        }
        district = "待核验"
        if not matches:
            reason = "outside_districts"
        elif "boundary" in matches.values():
            reason = "boundary"
        elif len(matches) > 1:
            reason = "overlap"
        else:
            name = spec["relations"][next(iter(matches))]
            if item.district not in ("待核验", name):
                reason = "tag_conflict"
            else:
                district = name
                reason = "spatial_fill" if item.district == "待核验" else "tag_agrees"
        output.append({**row, "district": district})
        evidence[item.community_id] = {
            "original_district": item.district,
            "reason": reason,
            "relations": matches,
        }
    return output, {
        "city": config.city_id,
        "attribution": spec["attribution"],
        "coord_type": "wgs84",
        "transformation": "none",
        "verification_status": "pending",
        "candidate_count": len(output),
        "relations": spec["relations"],
        "by_district": dict(Counter(row["district"] for row in output)),
        "by_reason": dict(Counter(row["reason"] for row in evidence.values())),
        "evidence": evidence,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    for name in ("input", "districts", "catalog", "output", "audit"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    inputs = (args.input, args.catalog, args.districts, args.config_dir / f"{args.city}.yaml")
    if len({path.resolve() for path in (*inputs, args.output, args.audit)}) != len(inputs) + 2:
        parser.error("Keep the original catalog, district inputs, city, output and audit files separate")
    config = CityConfigRegistry.load(args.config_dir)[args.city]
    spec = read_json(args.districts)
    rows, report = enrich(config, read_json(args.catalog), spec, read_districts(args.input, spec))
    write_artifact(args.output, rows)
    report["sha256"] = {str(path): checksum(path) for path in (*inputs, args.output)}
    write_artifact(args.audit, report)
    print(report["candidate_count"], report["by_district"], report["by_reason"])


if __name__ == "__main__":
    main()
