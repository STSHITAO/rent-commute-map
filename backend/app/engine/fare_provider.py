"""Directed fares with independent versioning and evidence semantics."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from ..config.city_config import FarePolicy, calculate_stepped_fare_fen
from .interfaces import FareQuote, FareStatus


def station_ids_hash(station_ids):
    canonical = json.dumps(sorted(station_ids), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class FareCell:
    fare_fen: int | None
    status: FareStatus
    policy_id: str | None
    evidence_id: str | None
    billed_distance_m: int | None

    def __post_init__(self):
        self.quote()
        distance = self.billed_distance_m
        if distance is not None and (type(distance) is not int or distance < 0):
            raise ValueError("Billing distance must be a nonnegative integer")
        if self.status != "unknown" and not self.evidence_id:
            raise ValueError("Known fares require evidence")
        if self.status == "official_rule" and (not self.policy_id or distance is None):
            raise ValueError("Rule-based fares require policy and verified distance")

    def quote(self):
        return FareQuote(self.fare_fen, self.status, self.evidence_id)


def is_unknown_scope(scope, excluded):
    components = scope.removeprefix("multi:").split("|") if scope.startswith("multi:") else [scope]
    return "unresolved" in components or any(component in excluded for component in components)


class FareMatrix:
    def __init__(self, data: dict, city: str, station_ids):
        stations = frozenset(station_ids)
        self.version = data["fare_version"]
        if (
            data["schema_version"] != 1 or data["city"] != city or not self.version
            or data["compatible_station_ids_hash"] != station_ids_hash(stations)
        ):
            raise ValueError("Fare matrix is incompatible with the metro stations")
        policies = [FarePolicy.model_validate(row) for row in data["policies"]]
        self.policies = {policy.policy_id: policy for policy in policies}
        if len(policies) != len(self.policies):
            raise ValueError("Duplicate fare policy ID")
        self.excluded = {scope for policy in policies for scope in policy.excluded_scope_ids}
        self.cells = {}
        for board, destinations in data["fares"].items():
            for alight, scopes in destinations.items():
                for scope, row in scopes.items():
                    cell = FareCell(**row)
                    if board not in stations or alight not in stations or not scope:
                        raise ValueError("Invalid fare station pair or scope")
                    if is_unknown_scope(scope, self.excluded) and cell.status != "unknown":
                        raise ValueError("An excluded scope cannot have a base fare")
                    if cell.status == "official_rule":
                        policy = self.policies.get(cell.policy_id)
                        if policy is None or scope not in policy.covered_scope_ids:
                            raise ValueError("Fare policy does not cover the billing scope")
                        if cell.fare_fen != calculate_stepped_fare_fen(cell.billed_distance_m, policy):
                            raise ValueError("Stored fare disagrees with the recorded policy")
                    self.cells[board, alight, scope] = cell

    @classmethod
    def load(cls, path: Path, city: str, station_ids):
        return cls(json.loads(path.read_bytes()), city, station_ids)


class MatrixFareProvider:
    def __init__(self, matrix: FareMatrix):
        self.matrix = matrix

    def lookup_fare(self, board_station_id: str, alight_station_id: str, fare_scope_id: str) -> FareQuote:
        cell = self.matrix.cells.get((board_station_id, alight_station_id, fare_scope_id))
        return cell.quote() if cell is not None else FareQuote()
