"""Match local official fare evidence to published station identities."""

import argparse
import csv
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from backend.app.db.release_files import checksum
from backend.app.engine.fare_provider import FareMatrix, MatrixFareProvider
from backend.app.engine.metro_provider import MetroNetwork
from backend.scripts.build_metro_graph import read_json, write_artifact


FARE_FIELDS = (
    "board_station_name", "alight_station_name", "board_station_id", "alight_station_id",
    "fare_scope_id", "evidence_type", "evidence_id", "fare_fen", "fare_yuan", "billed_distance_m",
)
TRUTH_FIELDS = ("case_id", "source_id", "home_lat", "home_lng", "workplace_lat", "workplace_lng", "observed_minutes",
                "observed_at", "evidence_id", "area", "distance_band", "transfers", "lines",
                "home_walk_band", "work_walk_band", "time_condition")
HOLDOUT_FIELDS = ("city", "layout", "rental_type", "price_type", "source_id", "source_listing_id",
                  "community_id", "monthly_rent", "evidence_id", "observed_at")


def _name(value):
    return unicodedata.normalize("NFC", value).strip()


class StationResolver:
    def __init__(self, stations, aliases=None):
        self.stations = {row.station_id: row for row in stations}
        self.names = defaultdict(set)
        for row in stations:
            self.names[_name(row.name)].add(row.station_id)
        for alias, targets in (aliases or {}).items():
            targets = [targets] if isinstance(targets, str) else targets
            if not _name(alias) or not targets or not isinstance(targets, list) or any(key not in self.stations for key in targets):
                raise ValueError("Alias mapping contains an invalid station identity")
            self.names[_name(alias)].update(targets)

    def resolve(self, name=None, key=None):
        options = self.names.get(_name(name), set()) if name else set()
        if key:
            if key not in self.stations or (name and key not in options):
                raise ValueError("STATION_ID_NAME_MISMATCH")
            return key
        if not options:
            raise ValueError("STATION_NOT_FOUND")
        if len(options) != 1:
            raise ValueError("AMBIGUOUS_STATION_NAME")
        return next(iter(options))


def load_rows(path, *, city=None):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as source:
            return list(csv.DictReader(source))
    rows = read_json(path)
    if isinstance(rows, dict):
        if rows.get("schema_version") != 1 or rows.get("city") != city:
            raise ValueError("Fare input schema or city mismatch")
        rows = rows["station_pairs"]
    if not isinstance(rows, list):
        raise ValueError("Expected an input array of evidence rows")
    return rows


def _integer(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ValueError("EXPECTED_NONNEGATIVE_INTEGER")


def _fare_fen(raw):
    fen, yuan = raw.get("fare_fen"), raw.get("fare_yuan")
    result = _integer(fen) if fen not in (None, "") else None
    if yuan not in (None, ""):
        match = re.fullmatch(r"([0-9]+)(?:\.([0-9]{1,2})0*)?", str(yuan))
        if not match:
            raise ValueError("INVALID_CURRENCY")
        whole, cents = match.groups()
        converted = int(whole) * 100 + int((cents or "").ljust(2, "0"))
        if result is not None and result != converted:
            raise ValueError("CONFLICTING_CURRENCY_FIELDS")
        result = converted
    if result is None:
        raise ValueError("MISSING_FARE_AMOUNT")
    return result


def _evidence(raw, resolver, *, verify=False):
    board = resolver.resolve(raw.get("board_station_name"), raw.get("board_station_id"))
    alight = resolver.resolve(raw.get("alight_station_name"), raw.get("alight_station_id"))
    if board == alight:
        raise ValueError("EXPECTED_DISTINCT_STATIONS")
    scope, evidence = raw.get("fare_scope_id"), raw.get("evidence_id")
    if not all(isinstance(value, str) and value.strip() for value in (scope, evidence)):
        raise ValueError("MISSING_SCOPE_OR_EVIDENCE_ID")
    kind = raw.get("evidence_type")
    row = {"board_station_id": board, "alight_station_id": alight, "fare_scope_id": scope.strip(),
           "evidence_id": evidence.strip(), "evidence_type": kind}
    if kind == "operator_station_pair":
        row["fare_fen"] = _fare_fen(raw)
    elif kind == "official_billed_distance" and not verify:
        row["billed_distance_m"] = _integer(raw.get("billed_distance_m"))
    else:
        raise ValueError("INVALID_EVIDENCE_TYPE")
    return row


def _key(row):
    return row["board_station_id"], row["alight_station_id"], row["fare_scope_id"]


def _issue(index, raw, error):
    if not isinstance(raw, dict):
        raw = {}
    return {"row": index, "reason": str(error), **{
        field: raw.get(field) for field in FARE_FIELDS[:5]
    }}


def import_evidence(city, rows, resolver, *, symmetric=False):
    grouped = defaultdict(list)
    unmatched = {}
    for index, raw in enumerate(rows, 1):
        try:
            if not isinstance(raw, dict):
                raise ValueError("EXPECTED_EVIDENCE_ROW")
            row = _evidence(raw, resolver)
        except (ValueError, TypeError, AttributeError) as error:
            unmatched[index] = _issue(index, raw, error)
            continue
        grouped[_key(row)].append((False, index, row))
        if symmetric:
            reverse = {**row, "board_station_id": row["alight_station_id"], "alight_station_id": row["board_station_id"]}
            grouped[_key(reverse)].append((True, index, reverse))
    selected = {}
    for key, items in grouped.items():
        values = {(row["evidence_type"], row.get("fare_fen"), row.get("billed_distance_m")) for _, _, row in items}
        if len(values) > 1:
            for _, index, _ in items:
                unmatched[index] = _issue(index, rows[index - 1], "CONFLICTING_DIRECTED_EVIDENCE")
        else:
            selected[key] = sorted(items, key=lambda item: item[:2])
    emitted = []
    for key in sorted(selected):
        available = [row for _, index, row in selected[key] if index not in unmatched]
        if available:
            emitted.append(available[0])
    return (
        {"schema_version": 1, "city": city, "station_pairs": emitted},
        {"input_count": len(rows), "matched_input_count": len(rows) - len(unmatched),
         "emitted_pair_count": len(emitted), "unmatched_count": len(unmatched),
         "unmatched": [unmatched[key] for key in sorted(unmatched)]},
    )


def verify_fares(rows, resolver, matrix):
    quote = MatrixFareProvider(matrix)
    pairs, keys = set(), set()
    matrix_evidence = {cell.evidence_id for cell in matrix.cells.values() if cell.evidence_id}
    discrepancies, matched = [], 0
    for index, raw in enumerate(rows, 1):
        try:
            if not isinstance(raw, dict):
                raise ValueError("EXPECTED_EVIDENCE_ROW")
            row = _evidence(raw, resolver, verify=True)
            key = _key(row)
            if key in keys or key[:2] in pairs:
                raise ValueError("DUPLICATE_REFERENCE_PAIR")
            keys.add(key)
            value = quote.lookup_fare(*key)
            if row["evidence_id"] in matrix_evidence:
                raise ValueError("REFERENCE_REUSES_MATRIX_EVIDENCE")
        except (ValueError, AttributeError, TypeError) as error:
            discrepancies.append(_issue(index, raw, error))
            continue
        pairs.add(key[:2])
        if value.fare_fen == row["fare_fen"]:
            matched += 1
        else:
            discrepancies.append({**_issue(index, raw, "FARE_MISMATCH"),
                                  "expected_fen": row["fare_fen"], "actual_fen": value.fare_fen})
    return {
        "fare_version": matrix.version, "input_count": len(rows), "independent_pair_count": len(pairs),
        "matched_count": matched, "agreement_rate": matched / len(rows) if rows else None,
        "passed": len(pairs) >= 50 and not discrepancies, "discrepancies": discrepancies,
    }


def init_templates(directory):
    directory.mkdir(parents=True, exist_ok=True)
    headers = {"fare_evidence.csv": FARE_FIELDS, "metro_truth.csv": TRUTH_FIELDS, "holdouts.csv": HOLDOUT_FIELDS}
    documents = {
        "fare_evidence.json": [], "metro_truth.json": {"schema_version": 1, "city": None, "version": None, "cases": []},
        "holdouts.json": [], "cases.json": [], "station_aliases.json": {},
    }
    if any((directory / name).exists() for name in (*headers, *documents)):
        raise ValueError("Templates already exist; use a new directory")
    for name, fields in headers.items():
        with (directory / name).open("x", encoding="utf-8", newline="") as destination:
            csv.writer(destination).writerow(fields)
    for name, data in documents.items():
        write_artifact(directory / name, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    template = modes.add_parser("init-templates")
    template.add_argument("--output-dir", required=True, type=Path)
    importer = modes.add_parser("import")
    importer.add_argument("--output", required=True, type=Path)
    importer.add_argument("--unmatched", required=True, type=Path)
    importer.add_argument("--symmetric", action="store_true")
    verify = modes.add_parser("verify")
    verify.add_argument("--fare", required=True, type=Path)
    verify.add_argument("--report", required=True, type=Path)
    for mode in (importer, verify):
        mode.add_argument("--input", required=True, type=Path)
        mode.add_argument("--metro", required=True, type=Path)
        mode.add_argument("--aliases", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "init-templates":
            init_templates(args.output_dir)
            return 0
        paths = [args.input, args.metro, *([args.aliases] if args.aliases else [])]
        paths.extend((args.output, args.unmatched) if args.mode == "import" else (args.fare, args.report))
        if len({path.resolve() for path in paths}) != len(paths):
            raise ValueError("Fare inputs and reports must use distinct paths")
        network = MetroNetwork.load(args.metro)
        resolver = StationResolver(network.stations, read_json(args.aliases) if args.aliases else None)
        rows = load_rows(args.input, city=network.city)
        if args.mode == "import":
            evidence, audit = import_evidence(network.city, rows, resolver, symmetric=args.symmetric)
            write_artifact(args.output, evidence)
            write_artifact(args.unmatched, audit)
            return int(bool(audit["unmatched_count"]) or not rows)
        matrix = FareMatrix.load(args.fare, network.city, resolver.stations)
        report = verify_fares(rows, resolver, matrix)
        write_artifact(args.report, {**report, "city": network.city, "metro_sha256": checksum(args.metro),
                                     "fare_sha256": checksum(args.fare), "truth_sha256": checksum(args.input)})
        return 0 if report["passed"] else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
