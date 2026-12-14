"""Separate city-scale geography for the local demo. No address or listing lookups."""

import argparse
import base64
import csv
import hashlib
import io
from collections import Counter
from pathlib import Path

import requests
import yaml

from backend.app.config.city_config import CityConfigRegistry
from backend.app.db.release_files import atomic_json
from backend.collection.client import BASE
from backend.collection.compounds import compounds
from backend.collection.entities import read
from backend.collection.paths import PLAN, rent_directory
from backend.collection.plans import plans


def legacy(city, spec, dest):
    meta = read(BASE / spec["historical_meta"])
    if meta["project"] != "shuijingoj/LianJiaCommunityData" or len(meta["sha"]) != 40:
        raise ValueError("Unexpected catalog")
    url = "https://api.github.com/repos/" + meta["project"] + "/git/blobs/" + meta["sha"]
    with requests.Session() as session:
        session.trust_env = False
        res = session.get(url, timeout=(10, 60), allow_redirects=False)
        res.raise_for_status()
        raw = base64.b64decode(res.json()["content"])
    if hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != meta["sha"]:
        raise ValueError("Unexpected revision")
    cfg = CityConfigRegistry.load()[city]
    areas = {
        name + "小区": d
        for d in spec["districts"]
        for name in (d, d.removesuffix("区"), d.removesuffix("新区"))
    }
    results = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"):
        if row["city_name"] != cfg.display_name or row["hier3"] not in areas:
            continue
        district = areas[row["hier3"]]
        key = row["community_id"].strip()
        name = row["community_name"].strip()
        if not name or not key.isdigit():
            continue
        try:
            lat, lng = float(row["latitude"]), float(row["longitude"])
        except (TypeError, ValueError):
            continue
        if not (-90 < lat < 90 and -180 < lng < 180):
            continue
        data = dict(
            source="lj2019",
            source_id=key,
            community_id=f"lj-{city}-{key}",
            city=city,
            name=name,
            district=district,
            subdistrict=row["hier4"].removesuffix("小区"),
            coord_type="bd09",
            lat=lat,
            lng=lng,
            source_url=url,
            license="历史目录，仅本机核查，未核准生产或再分发",
        )
        if results.setdefault(key, data) != data:
            raise ValueError("Conflicting catalog ID")
    atomic_json(dest, list(results.values()))
    print(city, "legacy", len(results), Counter(r["district"] for r in results.values()), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--city")
    parser.add_argument("--osm-only", action="store_true")
    args = parser.parse_args()
    for city, scope in reversed(list(plans(PLAN).items())):
        if args.city and args.city != city:
            continue
        folder = rent_directory() / city
        folder.mkdir(parents=True, exist_ok=True)
        if (
            not args.osm_only
            and scope.get("historical_meta")
            and (BASE / scope["historical_meta"]).is_file()
            and not (folder / "legacy.json").exists()
        ):
            try:
                legacy(city, scope, folder / "legacy.json")
            except requests.RequestException as exc:
                print("legacy unavailable", type(exc).__name__, flush=True)
        if not (folder / "classified-compounds.json").exists():
            base = yaml.safe_load(Path(scope["base"]).read_text(encoding="utf8"))
            ids = (
                read(Path(scope["base"]).parent / base["boundaries"])["relations"]
                if "boundaries" in base
                else None
            )
            rows, spec = compounds(
                city,
                scope["districts"],
                Path(scope["pbf"]),
                allow_partial=True,
                relation_ids=ids,
                label_features=True,
            )
            atomic_json(folder / "classified-compounds.json", rows)
            atomic_json(folder / "boundaries.json", spec)
            print(city, "OSM", len(rows), Counter(r["district"] for r in rows), flush=True)


if __name__ == "__main__":
    main()
