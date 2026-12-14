"""Inspect unmerged OSM service patterns without authorizing stations, transfers or fares."""

import argparse
from collections import defaultdict
from pathlib import Path

import numpy as np

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.db.release_files import checksum
from backend.app.engine.metro_graph import MetroGraph
from backend.scripts.build_fare_matrix import build_fares
from backend.scripts.build_metro_graph import (
    _stop_id,
    build_city,
    build_places,
    line_id,
    read_extracts,
    select_city_inputs,
    station_name,
    write_artifact,
)


def inspect_patterns(config, routes, stops):
    selected, named = select_city_inputs(config, routes, stops)
    patterns, lines = [], defaultdict(list)
    for route in selected:
        names, gaps = [], []
        for index, key in enumerate(route.stops):
            label = _stop_id(key)
            if label in named:
                names.append(named[label].name)
                continue
            names.append(None)
            reason = (
                "missing_node_or_way" if key not in stops else "outside" if stops[key].name else "unnamed"
            )
            gaps.append({"position": index, "stop": label, "reason": reason})
        lines[line_id(route)].append(names)
        patterns.append(
            {
                "relation_id": route.relation_id,
                "route": route.name,
                "line": line_id(route),
                "to": route.direction_id,
                "stops": names,
                "gaps": gaps,
                "destination_mismatch": bool(
                    route.direction_id and station_name(route.direction_id) != names[-1]
                ),
            }
        )
    # A difference warrants investigation. Branches and short services need not be symmetric.
    asymmetric = sorted(line for line, pair in lines.items() if len(pair) == 2 and pair[0] != pair[1][::-1])
    return patterns, asymmetric


def diagnose(config, inputs, output):
    if "releases" in (part.casefold() for part in output.resolve().parts) or output.exists():
        raise ValueError("Use a new diagnostic directory outside releases")
    routes, stops = read_extracts(inputs)
    patterns, asymmetric = inspect_patterns(config, routes, stops)
    empty = {"schema_version": 1, "city": config.city_id}
    metro = build_city(config, routes, stops, empty, "diagnostic-unmerged-raw-stops", inputs)
    ids = [row["station_id"] for row in metro["stations"]]
    places = build_places(config, metro, [], "diagnostic-stop-search")
    fare = build_fares(config, ids, {**empty, "station_pairs": []}, "diagnostic-no-fares")
    matrix = MetroGraph(metro, ids).station_minutes(ids)
    stats = {
        **metro["stats"],
        "states": len(metro["states"]),
        "edges": len(metro["edges"]),
        "nondiagonal_reachable_pairs": int(np.isfinite(matrix).sum()) - len(ids),
        "nondiagonal_stop_pairs": len(ids) * (len(ids) - 1),
        "known_fares": 0,
        "places": len(places["items"]),
        "gap_count": sum(len(pattern["gaps"]) for pattern in patterns),
        "asymmetric_lines": asymmetric,
    }
    # Envelopes are deliberately incompatible with the production readers.
    wrapper = {
        "diagnostic_only": True,
        "city": config.city_id,
        "attribution": "© OpenStreetMap contributors (ODbL) https://www.openstreetmap.org/copyright",
        "inputs": [{"file": path.name, "sha256": checksum(path)} for path in inputs],
        "limitations": [
            "Unmerged OSM stops are not physical stations.",
            "Operating flags are placeholders.",
            "No transfer or fare evidence.",
            "Uncalibrated run times.",
        ],
    }
    output.mkdir(parents=True, exist_ok=False)
    for name, artifact in (("metro", metro), ("places", places), ("fare", fare)):
        write_artifact(output / f"{name}.json", {**wrapper, f"draft_{name}": artifact})
    write_artifact(output / "audit.json", {**wrapper, "stats": stats, "patterns": patterns})
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--input", nargs="+", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    config = CityConfigRegistry.load(args.config_dir)[args.city]
    print(diagnose(config, args.input, args.output_dir))


if __name__ == "__main__":
    main()
