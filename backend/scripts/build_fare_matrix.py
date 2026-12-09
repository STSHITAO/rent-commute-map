"""Build a directed fare artifact using only local operator and billed-distance evidence."""

import argparse
from dataclasses import asdict
from pathlib import Path

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfig, CityConfigRegistry, calculate_stepped_fare_fen
from backend.app.engine.fare_provider import FareCell, FareMatrix, is_unknown_scope, station_ids_hash
from backend.app.engine.metro_provider import MetroNetwork
from backend.scripts.build_metro_graph import read_json, write_artifact


def build_fares(config: CityConfig, station_ids, evidence, version):
    policy = config.fare
    if evidence["schema_version"] != 1 or evidence["city"] != config.city_id:
        raise ValueError("Wrong city or schema for fare evidence")
    fares = {}
    for row in evidence["station_pairs"]:
        board, alight, scope = (row[key] for key in ("board_station_id", "alight_station_id", "fare_scope_id"))
        kind = row["evidence_type"]
        identifier = row.get("evidence_id")
        cell = FareCell(None, "unknown", None, None, None)
        if kind not in {"operator_station_pair", "official_billed_distance", "unknown"}:
            raise ValueError("Unsupported fare evidence type")
        if kind != "unknown" and not identifier:
            raise ValueError("Missing fare evidence ID")
        if not is_unknown_scope(scope, policy.excluded_scope_ids):
            if kind == "operator_station_pair":
                amount = row["fare_fen"]
                if amount is None:
                    raise ValueError("Missing fare in operator station-pair record")
                cell = FareCell(amount, "verified", None, identifier, row.get("billed_distance_m"))
            elif kind == "official_billed_distance" and scope in policy.covered_scope_ids:
                distance = row["billed_distance_m"]
                cell = FareCell(
                    calculate_stepped_fare_fen(distance, policy), "official_rule", policy.policy_id, identifier, distance,
                )
        scopes = fares.setdefault(board, {}).setdefault(alight, {})
        if scope in scopes:
            raise ValueError("Duplicate directed fare record")
        scopes[scope] = asdict(cell)
    data = {
        "schema_version": 1, "city": config.city_id, "fare_version": version,
        "compatible_station_ids_hash": station_ids_hash(station_ids),
        "policies": [policy.model_dump(mode="json")], "fares": fares,
    }
    FareMatrix(data, config.city_id, station_ids)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--metro", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    config = CityConfigRegistry.load(args.config_dir).get(args.city)
    network = MetroNetwork.load(args.metro)
    if not config or network.city != args.city:
        parser.error("Expected a city config and metro artifact for --city")
    write_artifact(args.output, build_fares(
        config, [station.station_id for station in network.stations], read_json(args.evidence), args.version,
    ))


if __name__ == "__main__":
    main()
