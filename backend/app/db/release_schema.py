"""Frozen production tables and read-only SQLite integrity checks."""

import re
import sqlite3
from contextlib import closing
from functools import cache


PRODUCTION_DDL = """
PRAGMA foreign_keys = ON;
CREATE TABLE communities (
  city TEXT NOT NULL, community_id TEXT NOT NULL, name TEXT NOT NULL, district TEXT NOT NULL,
  subdistrict TEXT, lat REAL NOT NULL CHECK(lat BETWEEN -90 AND 90),
  lng REAL NOT NULL CHECK(lng BETWEEN -180 AND 180),
  h3_res8 TEXT NOT NULL, h3_res9 TEXT NOT NULL, catalog_version TEXT NOT NULL,
  PRIMARY KEY(city, community_id)
);
CREATE TABLE community_rent_snapshots (
  city TEXT NOT NULL, community_id TEXT NOT NULL, layout TEXT NOT NULL,
  rental_type TEXT NOT NULL, price_type TEXT NOT NULL, rent_version TEXT NOT NULL,
  observed_from TEXT NOT NULL, observed_to TEXT NOT NULL CHECK(observed_to >= observed_from),
  rent_p25 REAL NOT NULL CHECK(rent_p25 > 0), rent_median REAL NOT NULL, rent_p75 REAL NOT NULL,
  independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count > 0),
  area_p25 REAL, area_p75 REAL,
  confidence TEXT NOT NULL CHECK(confidence IN ('qualified','reference')),
  approved_source_ids_json TEXT NOT NULL,
  CHECK(rent_p25 <= rent_median AND rent_median <= rent_p75),
  CHECK((area_p25 IS NULL AND area_p75 IS NULL) OR
        (area_p25 IS NOT NULL AND area_p75 IS NOT NULL AND area_p25 > 0 AND area_p75 >= area_p25)),
  CHECK(confidence <> 'qualified' OR independent_sample_count >= 6),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, community_id),
  FOREIGN KEY(city, community_id) REFERENCES communities(city, community_id)
);
CREATE TABLE coarse_grid_snapshots (
  city TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  rent_version TEXT NOT NULL, h3_cell TEXT NOT NULL,
  rent_p25 REAL, rent_median REAL, rent_p75 REAL, independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count >= 0),
  community_count INTEGER NOT NULL CHECK(community_count >= 0), coverage TEXT NOT NULL CHECK(coverage IN ('qualified','reference','missing')),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, h3_cell)
);
CREATE TABLE coarse_station_snapshots (
  city TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  rent_version TEXT NOT NULL, metro_version TEXT NOT NULL, station_id TEXT NOT NULL,
  rent_p25 REAL, rent_median REAL, rent_p75 REAL, independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count >= 0),
  community_count INTEGER NOT NULL CHECK(community_count >= 0), coverage TEXT NOT NULL CHECK(coverage IN ('qualified','reference','missing')),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, metro_version, station_id)
);
CREATE INDEX idx_release_communities_grid ON communities(city, h3_res8);
CREATE INDEX idx_release_qualified ON community_rent_snapshots(city, layout, rental_type, price_type, rent_version, confidence);
"""
PRODUCTION_TABLES = ("communities", "community_rent_snapshots", "coarse_grid_snapshots", "coarse_station_snapshots")


def open_readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    return db


def _schema_objects(db):
    return {
        (row[0], row[1]): re.sub(r"\s+", "", row[2]).casefold()
        for row in db.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
    }


@cache
def _expected_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(PRODUCTION_DDL)
        return _schema_objects(db)


def verify_aggregate_schema(db):
    if _schema_objects(db) != _expected_schema():
        raise ValueError("INVALID_PRODUCTION_SCHEMA_OR_PRIVATE_FIELDS")


def verify_database_integrity(db):
    verify_aggregate_schema(db)
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLITE_INTEGRITY_CHECK_FAILED")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLITE_FOREIGN_KEY_CHECK_FAILED")
