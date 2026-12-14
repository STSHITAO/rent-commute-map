"""Aggregate reviewed units from local batches using aligned time and transport inputs."""

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from itertools import chain

import numpy as np

from ..services.geo import Point, distance_matrix_km
from .quality_gate import ListingMatches, grade_quality, holdout_diagnostics, verify_holdouts
from .rent_contract import UnitPlan, local_day, parse_instant, timestamp


@dataclass(frozen=True, slots=True)
class PreparedUnit:
    manifest: dict
    evidence: dict
    communities: tuple[dict, ...]
    rents: tuple[dict, ...]
    grids: tuple[dict, ...]
    stations: tuple[dict, ...]
    diagnostics: dict

    @property
    def accepted(self):
        return self.manifest["quality"]["accepted"]


def _stats(rows):
    p25, median, p75 = np.percentile([row["monthly_rent"] for row in rows], [25, 50, 75])
    return {"rent_p25": float(p25), "rent_median": float(median), "rent_p75": float(p75)}


def _coarse(rows, qualifying_ids):
    communities = {row["community_id"] for row in rows}
    stats = _stats(rows) if rows else dict.fromkeys(("rent_p25", "rent_median", "rent_p75"))
    return {
        **stats, "independent_sample_count": len(rows), "community_count": len(communities),
        "coverage": ("qualified" if qualifying_ids.intersection(communities) else "reference") if rows else "missing",
    }


def _load_batches(db, plan, config, sources, today, now):
    rows = {}
    districts = set()
    for batch_id in plan.batch_ids:
        batch = db.execute("SELECT * FROM collection_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if not batch or batch["city"] != plan.city or batch["status"] != "complete":
            raise ValueError("BATCH_NOT_COMPLETE_OR_WRONG_CITY")
        if parse_instant(batch["finished_at"]) > now:
            raise ValueError("BATCH_COMPLETED_IN_FUTURE")
        first, last = date.fromisoformat(batch["window_from"]), date.fromisoformat(batch["window_to"])
        if not (plan.window_from <= first <= last <= plan.window_to):
            raise ValueError("BATCH_OUTSIDE_APPROVED_SAMPLING_WINDOW")
        if batch["source_id"] == "benchmark_seed":
            raise ValueError("BENCHMARK_SEED_NOT_PUBLISHABLE")
        sources.require(batch["source_id"], "production_aggregation", today)
        rows[batch_id] = batch
        districts.update(
            scope["district"] for scope in json.loads(batch["declared_scopes_json"])
            if (scope["layout"], scope["rental_type"], scope["price_type"]) == plan.key
        )
    return rows, districts


def _latest_rows(db, plan, batches, config, now, matches):
    placeholders = ",".join("?" for _ in batches)
    # Links retain the scope of repeated rows without duplicating their statistical weight.
    base = f"""
      FROM batch_observation_links l JOIN collection_batches b USING(batch_id)
      JOIN {{table}} o ON o.source_id=b.source_id AND o.source_listing_id=l.source_listing_id
         AND o.observed_at=l.observed_at
      {{join}}
      WHERE l.batch_id IN ({placeholders}) {{filters}}
    """
    matched = db.execute(
        "SELECT DISTINCT o.*, c.name, c.district, c.subdistrict, c.lat, c.lng, c.h3_res8, c.h3_res9, "
        "c.catalog_version, c.verification_status" + base.format(
            table="rent_observations", join="JOIN community_catalog c USING(community_id)", filters="",
        ), tuple(batches),
    )
    unmatched = db.execute(
        "SELECT DISTINCT o.*" + base.format(
            table="unmatched_observations", join="", filters="AND o.status='pending'",
        ), tuple(batches),
    )
    identities, latest = set(), {}
    for stored, matched_row in chain(((row, True) for row in matched), ((row, False) for row in unmatched)):
        row = dict(stored)
        observed_at = parse_instant(row["observed_at"])
        day = local_day(observed_at, config)
        if observed_at > now or not plan.contains(day):
            raise ValueError("OBSERVATION_OUTSIDE_APPROVED_SAMPLING_WINDOW")
        if not matched_row:
            row.update(json.loads(row["normalized_payload_json"]))
        if row["source_id"] == "benchmark_seed" or row["data_tier"] != "observed":
            raise ValueError("BENCHMARK_SEED_NOT_PUBLISHABLE")
        row["day"] = day
        row["coordinate_ok"] = matched_row and row["verification_status"] == "verified" and config.contains_point(
            Point(lat=row["lat"], lng=row["lng"]),
        )
        identity = matches.key((row["source_id"], row["source_listing_id"]))
        identities.add(identity)
        priority = (
            observed_at, {"active": 0, "unknown": 1, "inactive": 2}[row["listing_status"]],
            row["coordinate_ok"], row["source_id"], row["source_listing_id"],
        )
        if identity not in latest or priority > latest[identity][0]:
            latest[identity] = priority, row
    return identities, [row for _, row in latest.values() if row["listing_status"] == "active"]


def _matches_scope(row, key):
    if (row["layout"], row["rental_type"], row["price_type"]) == key:
        return True
    return any(
        (scope["layout"], scope["rental_type"], scope["price_type"]) == key
        for scope in row.get("possible_scopes", ())
    )


def _summaries(config, grouped, network, common, metro_version):
    station_list = [station for station in network.stations if station.operating and config.contains_point(station.point)]
    ordered = sorted(grouped)
    places = [Point(lat=grouped[key][0]["lat"], lng=grouped[key][0]["lng"]) for key in ordered]
    walks = distance_matrix_km(places, [station.point for station in station_list])
    walks *= config.access.detour_factor * 60 / config.access.walk_speed_kmh
    covered_by_station = [[] for _ in station_list]
    grids = defaultdict(list)
    near_metro = set()
    for index, key in enumerate(ordered):
        rows = grouped[key]
        grids[rows[0]["h3_res8"]].extend(rows)
        for column in np.flatnonzero(walks[index] <= config.access.coverage_walk_minutes):
            near_metro.add(key)
            covered_by_station[column].extend(rows)
    qualifying_ids = {key for key, rows in grouped.items() if len(rows) >= 6}
    grid_rows = tuple({**common, "h3_cell": key, **_coarse(rows, qualifying_ids)} for key, rows in sorted(grids.items()))
    station_rows = tuple(
        {**common, "metro_version": metro_version, "station_id": station.station_id, **_coarse(rows, qualifying_ids)}
        for station, rows in zip(station_list, covered_by_station, strict=True)
    )
    return grid_rows, station_rows, near_metro


def prepare_unit(store, plan: UnitPlan, network, holdouts, matches: ListingMatches, *, now: datetime, db=None,
                 training_identities=frozenset()):
    if db is None:
        with store.read() as connection:
            return prepare_unit(store, plan, network, holdouts, matches, now=now, db=connection,
                                training_identities=training_identities)
    now = parse_instant(now)
    config = store.cities[plan.city]
    today = local_day(now, config)
    plan.check_publish_date(today)
    if network.city != plan.city or not network.version:
        raise ValueError("A matching, versioned metro artifact is required")
    batches, declared_districts = _load_batches(db, plan, config, store.sources, today, now)
    identity_keys, observations = _latest_rows(db, plan, batches, config, now, matches)
    in_scope = [row for row in observations if _matches_scope(row, plan.key)]
    matched = [row for row in in_scope if row["coordinate_ok"]]
    observed_districts = {row["district"] for row in matched}
    groups = defaultdict(list)
    for row in matched:
        groups[row["community_id"]].append(row)
    common = {
        "city": plan.city, "layout": plan.layout, "rental_type": plan.rental_type,
        "price_type": plan.price_type, "rent_version": plan.rent_version,
    }
    # Use the actual independent listing rents, including sparse communities in regional aggregates.
    grids, stations, near_metro = _summaries(config, groups, network, common, network.version)
    summaries, community_rows = [], []
    for key, rows in sorted(groups.items()):
        if len(rows) < 3:
            continue
        dates = [row["day"] for row in rows]
        areas = [row["area_sqm"] for row in rows if row["area_sqm"] is not None]
        p25, p75 = map(float, np.percentile(areas, [25, 75])) if len(areas) >= 3 else (None, None)
        summaries.append({
            **common, "community_id": key, "observed_from": min(dates).isoformat(), "observed_to": max(dates).isoformat(),
            **_stats(rows), "independent_sample_count": len(rows), "area_p25": p25, "area_p75": p75,
            "confidence": "qualified" if len(rows) >= 6 else "reference",
            "approved_source_ids_json": json.dumps(sorted({row["source_id"] for row in rows}), separators=(",", ":")),
        })
        cols = ("city", "community_id", "name", "district", "subdistrict", "lat", "lng", "h3_res8", "h3_res9", "catalog_version")
        community_rows.append({column: rows[0][column] for column in cols})
    qualified = {row["community_id"]: row["rent_median"] for row in summaries if row["confidence"] == "qualified"}
    checked = [row for row in holdouts if row.city == plan.city and row.key == plan.key]
    holdout_count, error, validation_sources = verify_holdouts(
        checked, store.sources, matches, identity_keys | training_identities, today, qualified,
        plan=plan, config=config, training_sources={batch["source_id"] for batch in batches.values()},
    )
    diagnostics = holdout_diagnostics(
        checked, qualified, {key: rows[0]["district"] for key, rows in groups.items()}, near_metro,
        {(row["community_id"], row["monthly_rent"]) for row in matched},
    )
    districts = sorted(declared_districts & observed_districts)
    city_count = sum(
        row["coordinate_ok"] and row["rental_type"] == "entire" and row["price_type"] == "listing"
        for row in observations if row.get("district") in set(config.rent_collection.required_districts)
    )
    quality = grade_quality(
        config, plan, complete_districts=districts, independent_sample_count=len(matched),
        city_independent_sample_count=city_count, qualified_communities=len(qualified),
        eligible_stations=len(stations), covered_stations=sum(row["coverage"] == "qualified" for row in stations),
        coordinate_match_rate=len(matched) / len(in_scope) if in_scope else 0.0,
        holdout_count=holdout_count, rent_mdape=error,
    )
    dates = [row["day"] for row in matched]
    approved_sources = sorted({row["source_id"] for row in matched})
    evidence = {
        "schema_version": 1, **common, "review_id": plan.review_id,
        "window_from": plan.window_from.isoformat(), "window_to": plan.window_to.isoformat(),
        "observed_from": min(dates).isoformat() if dates else None,
        "observed_to": max(dates).isoformat() if dates else None,
        "covered_districts": districts, "coverage_metro_version": network.version,
        "approved_source_ids": approved_sources, "validation_source_ids": validation_sources, "quality": asdict(quality),
    }
    manifest = {
        **common, "published_at": timestamp(now),
        **{key: evidence[key] for key in ("window_from", "window_to", "observed_from", "observed_to",
                                         "approved_source_ids", "quality", "coverage_metro_version")},
    }
    return PreparedUnit(manifest, evidence, tuple(community_rows), tuple(summaries), grids, stations, diagnostics)
