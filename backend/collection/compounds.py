"""Named residential areas from local OSM polygons."""

import re

from backend.app.services.geo import Point
from backend.collection.catalog import district_of
from backend.collection.catalog_sources import public_name
from backend.scripts.build_metro_graph import chinese_name
from backend.scripts.osm_districts import read_districts


def compounds(city, districts, path, *, allow_partial=False, relation_ids=None, label_features=False):
    import osmium

    selected = {}
    levels = set()
    for r in osmium.FileProcessor(path, osmium.osm.RELATION):
        if r.tags.get("boundary") != "administrative":
            continue
        if relation_ids is not None and str(r.id) not in relation_ids:
            continue
        if (name := chinese_name(r.tags)) in districts:
            selected[str(r.id)] = name
            levels.add(r.tags.get("admin_level"))
    if set(selected.values()) != set(districts) or len(levels) != 1:
        raise ValueError(f"Ambiguous or missing districts {selected} {levels}")
    spec = dict(city=city, relations=selected, admin_level=levels.pop())
    shapes = read_districts(path, spec, allow_partial=allow_partial)
    boundaries = {selected[str(k)]: shape for k, shape in shapes.items()}
    if allow_partial:
        spec["missing_geometry"] = sorted(set(districts) - boundaries.keys())
        spec["relations"] = {str(k): selected[str(k)] for k in shapes}
        if not boundaries:
            raise ValueError("No complete district polygons")
    rows = []
    areas = osmium.FileProcessor(path).with_areas().with_filter(osmium.filter.EntityFilter(osmium.osm.AREA))
    for area in areas:
        kind = area.tags.get("landuse")
        if kind != "residential" and area.tags.get("building") != "apartments":
            continue
        name = chinese_name(area.tags).strip()
        if not public_name(name) or re.search(
            r"栋|单元|酒店|宿舍|教工|学生|[A-Za-z0-9]座$|^[0-9A-Za-z-]+[号楼]?$", name
        ):
            continue
        ring = max(
            (
                [Point(lat=v.location.lat, lng=v.location.lon) for v in line if v.location.valid()]
                for line in area.outer_rings()
            ),
            key=len,
            default=[],
        )
        if len(ring) < 4:
            continue
        point = Point(
            lat=sum(v.lat for v in ring[:-1]) / (len(ring) - 1),
            lng=sum(v.lng for v in ring[:-1]) / (len(ring) - 1),
        )
        if not (d := district_of(point, boundaries)):
            continue
        osm_id = ("way/" if area.from_way() else "relation/") + str(area.orig_id())
        rows.append(
            dict(
                city=city,
                district=d,
                name=name,
                source="osm",
                source_id=osm_id,
                community_id="osm-" + osm_id.replace("/", "-"),
                lat=point.lat,
                lng=point.lng,
                coord_type="wgs84",
                source_url="https://www.openstreetmap.org/" + osm_id,
                license="© OpenStreetMap contributors, ODbL 1.0",
            )
        )
        if label_features:
            rows[-1]["feature"] = "residential" if kind == "residential" else "building"
    return rows, spec
