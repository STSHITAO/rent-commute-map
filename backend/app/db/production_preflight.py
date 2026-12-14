"""Private acceptance ledger. Only a reviewed immutable snapshot can be activated."""

import hashlib
import json
import re
from contextlib import closing

from ..engine.metro_provider import MetroNetwork
from ..services.geo import Point, distance_matrix_km
from ..services.perf_report import validate_report
from .release_files import checksum, safe_artifact
from .release_schema import open_readonly
from .rent_contract import local_day, parse_day, parse_instant

REPORTS = ("collection", "compliance", "metro", "fare", "optimization", "performance")


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def unit_name(unit):
    return "/".join(unit[key] for key in ("city", "layout", "rental_type", "price_type"))


def _check(ok, message):
    if not ok:
        raise ValueError("PREFLIGHT_" + message)


def candidate_root(root, release_id):
    return safe_artifact(root, f"data/local/wp4b/candidates/{release_id}")


def inputs(db, plans, holdouts, matches, store):
    """Read within the same transaction as the published aggregation."""
    result = {}
    for plan in plans:
        key = unit_name(plan.model_dump())
        batches = {}
        observed_days = set()
        for batch in plan.batch_ids:
            row = db.execute("SELECT * FROM collection_batches WHERE batch_id=?", (batch,)).fetchone()
            batches[batch] = {
                "source_id": row["source_id"],
                "input_sha256": row["input_sha256"],
                "metadata_sha256": digest(dict(row)),
            }
            # Use original linked observations before quarterly deduplication. A repeat
            # on day two can replace every first-round value in the aggregate.
            dates = db.execute(
                """SELECT DISTINCT o.observed_at FROM batch_observation_links l
                   JOIN rent_observations o ON o.source_id=? AND o.source_listing_id=l.source_listing_id
                     AND o.observed_at=l.observed_at
                   WHERE l.batch_id=? AND o.city=? AND o.layout=? AND o.rental_type=? AND o.price_type=?
                     AND o.data_tier='observed' AND o.listing_status='active'""",
                (row["source_id"], batch, plan.city, *plan.key),
            )
            for (instant,) in dates:
                day = local_day(parse_instant(instant), store.cities[plan.city])
                store.sources.require(row["source_id"], "local_observation", day)
                observed_days.add(day.isoformat())
        samples = [h.model_dump(mode="json") for h in holdouts if h.city == plan.city and h.key == plan.key]
        result[key] = {
            "plan": plan.model_dump(mode="json"),
            "batches": batches,
            "observation_days": sorted(observed_days),
            "holdouts_sha256": digest(samples),
            "matches_sha256": digest(sorted(matches.groups.items())),
        }
    return result


def binding(publisher, staged, manifest, incoming, previous):
    old = previous["units"] if previous else {}
    units = {}
    for unit in manifest["rent_units"]:
        key = unit_name(unit)
        material = incoming.get(key) or old.get(key)
        _check(material and material["plan"]["rent_version"] == unit["rent_version"], "UNIT_INPUT_MISMATCH")
        units[key] = material
    _check(units, "EMPTY")
    cities = {u["city"] for u in manifest["rent_units"]}
    return {
        "manifest_sha256": checksum(staged / "release_manifest.json"),
        "units": units,
        "release_id": manifest["release_id"],
        "algorithm_version": manifest["algorithm_version"],
        "artifacts": manifest["artifacts"],
        "traffic": manifest["traffic"],
        "config_sha256": digest({c: publisher.cities[c].model_dump(mode="json") for c in cities}),
        "registry_sha256": digest([r.model_dump(mode="json") for r in publisher.sources.values()]),
    }


def _coverage(directory, unit, traffic, config):
    graph = MetroNetwork.load(safe_artifact(directory, traffic["metro_path"]))
    stations = [s.point for s in graph.stations if s.operating and config.contains_point(s.point)]
    with closing(open_readonly(directory / "rent_map.db")) as db:
        homes = [
            Point(lat=r["lat"], lng=r["lng"])
            for r in db.execute(
                """SELECT c.lat,c.lng FROM community_rent_snapshots r JOIN communities c USING(city,community_id)
               WHERE r.city=? AND layout=? AND rental_type=? AND price_type=? AND confidence='qualified'""",
                tuple(unit[k] for k in ("city", "layout", "rental_type", "price_type")),
            )
        ]
    _check(stations and homes and all(config.contains_point(p) for p in homes), "SERVICE_AREA")
    walk = (
        distance_matrix_km(homes, stations) * config.access.detour_factor * 60 / config.access.walk_speed_kmh
    )
    _check(
        (walk.min(axis=0) <= config.access.coverage_walk_minutes).mean()
        >= config.rent_collection.min_station_coverage,
        "CURRENT_STATION_COVERAGE",
    )


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _metric(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit


def _rate(value):
    return type(value) in (int, float) and 0 <= value <= 1


def _count(value, minimum):
    return type(value) is int and value >= minimum


def validate_unit(unit, material, reports, bound):
    collection, compliance, metro, fare, opt, perf = (reports[name] for name in REPORTS)
    traffic = bound["traffic"][unit["city"]]
    graph_hash = bound["artifacts"][traffic["metro_path"]]["sha256"]
    fare_hash = bound["artifacts"][traffic["fare_path"]]["sha256"]
    _check(
        collection["batch_inputs"] == material["batches"]
        and collection["campaign_id"].strip()
        and collection["gaps"] == []
        and _count(collection["unreviewed"], 0)
        and collection["unreviewed"] == 0
        and collection["entity_audit_passed"] is True
        and collection["holdout_independence_reviewed"] is True,
        "COLLECTION",
    )
    rounds = collection["rounds"]
    _check(
        [r["round_no"] for r in rounds] == [1, 2]
        and all(
            _count(r["round_no"], 1)
            and _count(r["declared_pages"], 1)
            and _count(r["done_pages"], 1)
            and r["done_pages"] == r["declared_pages"]
            and r["complete"] is True
            and r["date"] in material["observation_days"]
            for r in rounds
        )
        and parse_day(unit["window_from"])
        <= parse_day(rounds[0]["date"])
        < parse_day(rounds[1]["date"])
        <= parse_day(unit["window_to"]),
        "TWO_ROUNDS",
    )
    _check(
        compliance["review_id"].strip()
        and all(
            compliance[k] is True
            for k in (
                "production_use",
                "privacy",
                "attribution",
                "license",
                "zero_simulated",
                "operating_network_verified",
            )
        ),
        "COMPLIANCE",
    )
    _check(
        metro["city"] == unit["city"]
        and metro["metro_version"] == traffic["metro_version"]
        and metro["metro_sha256"] == graph_hash
        and metro["independence_checked"] is True
        and _sha(metro["truth_sha256"])
        and _sha(metro["calibration_sha256"])
        and metro["truth_sha256"] != metro["calibration_sha256"]
        and metro["passed"] is True
        and _count(metro["case_count"], 100)
        and metro["case_count"] == metro["evaluated_count"]
        and metro["unevaluated_case_ids"] == []
        and _metric(metro["mae_minutes"], 5)
        and _metric(metro["p90_minutes"], 10),
        "METRO_TRUTH",
    )
    _check(
        fare["city"] == unit["city"]
        and fare["fare_version"] == traffic["fare_version"]
        and fare["metro_sha256"] == graph_hash
        and fare["fare_sha256"] == fare_hash
        and _sha(fare["truth_sha256"])
        and fare["passed"] is True
        and fare["discrepancies"] == []
        and _count(fare["independent_pair_count"], 50)
        and fare["matched_count"] == fare["input_count"] == fare["independent_pair_count"]
        and _rate(fare["agreement_rate"])
        and fare["agreement_rate"] == 1,
        "FARE_TRUTH",
    )
    _check(
        opt["manifest_sha256"] == bound["manifest_sha256"]
        and opt["city"] == unit["city"]
        and opt["layout"] == unit["layout"]
        and opt["passed"] is True
        and opt["fixture"] is False
        and _sha(opt["cases_sha256"])
        and _count(opt["single"], 1)
        and _count(opt["couple"], 1)
        and opt["oracle_matches"] == opt["query_count"] == opt["single"] + opt["couple"]
        and all(
            _count(opt[k], 0)
            for k in (
                "routing_failure_queries",
                "best_value_count",
                "known_route_fares",
                "oracle_matches",
                "query_count",
                "directed_pairs",
            )
        )
        and opt["routing_failure_queries"] == 0
        and _count(opt["feasible_routes"], 1)
        and _count(opt["known_pairs"], fare["independent_pair_count"])
        and all(
            _rate(opt[k])
            for k in (
                "directed_pair_coverage",
                "route_coverage",
                "best_value_rate",
                "missing_fare_rate",
                "unverified_tie_rate",
                "missing_or_tie_rate",
            )
        )
        and _count(opt["feasible_queries"], 1)
        and opt["best_value_count"] <= opt["feasible_queries"] <= opt["query_count"]
        and max(opt["missing_fare_rate"], opt["unverified_tie_rate"]) <= opt["missing_or_tie_rate"]
        and opt["missing_or_tie_rate"] <= opt["missing_fare_rate"] + opt["unverified_tie_rate"] + 1e-12
        and opt["best_value_count"] / opt["query_count"] == opt["best_value_rate"]
        and opt["known_pairs"] / opt["directed_pairs"] == opt["directed_pair_coverage"]
        and opt["known_route_fares"] / opt["feasible_routes"] == opt["route_coverage"],
        "OPTIMIZATION",
    )
    measured = perf["release"]
    _check(
        not validate_report(perf, candidate=True)
        and measured["manifest_sha256"] == bound["manifest_sha256"]
        and all(
            measured[k] == unit[k] for k in ("city", "layout", "rent_version", "observed_from", "observed_to")
        )
        and all(measured[k] == bound[k] for k in ("release_id", "algorithm_version"))
        and all(measured[k] == traffic[k] for k in traffic if k.endswith("_version"))
        and parse_instant(measured["published_at"]) == parse_instant(unit["published_at"])
        and all(measured[k] == unit[k] for k in ("approved_source_ids", "coverage_metro_version"))
        and all(
            measured[k] == unit["quality"][k]
            for k in ("qualified_communities", "covered_stations", "eligible_stations")
        ),
        "PERFORMANCE",
    )


def review(root, bound, manifest):
    """Evidence is never copied into the public aggregate directory."""
    approval = json.loads(safe_artifact(root, "approval.json").read_bytes())
    _check(
        approval["binding_sha256"] == digest(bound)
        and approval["reviewer"].strip()
        and set(approval["reports"]) == set(bound["units"]),
        "BINDING",
    )
    for unit in manifest["rent_units"]:
        name = unit_name(unit)
        hashes = approval["reports"][name]
        _check(set(hashes) == set(REPORTS), "REPORT_SET")
        reports = {}
        for kind in REPORTS:
            data = safe_artifact(root, f"{name}/{kind}.json").read_bytes()
            _check(hashlib.sha256(data).hexdigest() == hashes[kind], "REPORT_CHECKSUM")
            reports[kind] = json.loads(data)
        validate_unit(unit, bound["units"][name], reports, bound)
    return digest(approval)


def verify(publisher, directory, manifest, bound):
    root = candidate_root(publisher.root, manifest["release_id"])
    _check(set(bound["traffic"]) == {u["city"] for u in manifest["rent_units"]}, "UNREVIEWED_TRAFFIC_CITY")
    for unit in manifest["rent_units"]:
        config = publisher.cities[unit["city"]]
        _check(
            config.service_area.status == "verified" and unit["layout"] in config.open_layouts,
            "CITY_OR_LAYOUT_CLOSED",
        )
        _check(unit["rental_type"] == "entire" and unit["price_type"] == "listing", "RENT_SCOPE")
        first = local_day(parse_instant(unit["published_at"]), config)
        _check((first - parse_day(unit["window_to"])).days <= 14, "LATE_FIRST_RELEASE")
        _coverage(directory, unit, manifest["traffic"][unit["city"]], config)
    try:
        proof = review(root, bound, manifest)
    except (OSError, KeyError, TypeError, AttributeError, ArithmeticError, IndexError) as exc:
        raise ValueError("PREFLIGHT_MISSING_OR_INVALID_EVIDENCE") from exc
    return {"binding": bound, "approval_sha256": proof}
