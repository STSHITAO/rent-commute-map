"""Validate district boundaries and project public map markers."""

import re

from backend.app.services.geo import Coordinates
from backend.collection.catalog_sources import public_name
from backend.scripts.osm_districts import _position


def project(body, kind="zf"):
    if str(body.get("code")) != "200":
        raise ValueError("Unexpected marker response")
    layer = body["data"][kind + "list"]
    if "loupanList" not in layer:
        print(
            "No marker layer",
            list(layer.keys())[:8] if isinstance(layer, dict) else type(layer).__name__,
            flush=True,
        )
        return 0, []
    hits = layer["loupanList"]["hit"]
    output = []
    for h in hits:
        key = str(h.get("newcode"))
        if not re.fullmatch(r"[1-9][0-9]*", key) or not public_name(h.get("projname")):
            continue
        try:
            pt = Coordinates(lat=float(h["y"]), lng=float(h["x"]))
        except (ValueError, TypeError, KeyError):
            continue
        output.append(
            dict(source_id=key, name=h["projname"], lat=pt.lat, lng=pt.lng, raw_district=h.get("district"))
        )
    return len(hits), output


def district_of(point, polygons):
    areas = [(k, pos) for k, shape in polygons.items() if (pos := _position(point, shape))]
    if len(areas) == 1 and areas[0][1] == "inside":
        return areas[0][0]
    return None
