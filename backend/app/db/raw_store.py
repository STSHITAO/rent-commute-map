"""Local observation intake, deduplicated batch provenance and reviewed matching."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Literal

import h3
from pydantic import Field

from ..config.city_config import CityConfigRegistry
from ..config.source_registry import SourceRegistry
from ..services.geo import CoordType, Coordinates, Point, distance_km, to_wgs84
from .rent_contract import CollectionBatch, Identifier, Name, StrictModel, local_day, parse_instant, timestamp


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RAW_DB = ROOT / "data" / "local" / "raw_observations.db"

RAW_DDL = """
PRAGMA foreign_keys = ON;
CREATE TABLE collection_batches (
  batch_id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL, city TEXT NOT NULL,
  window_from TEXT NOT NULL, window_to TEXT NOT NULL CHECK(window_to >= window_from),
  declared_scopes_json TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL CHECK(status IN ('pending','partial','complete','rejected')),
  input_sha256 TEXT NOT NULL
);
CREATE TABLE community_catalog (
  community_id TEXT PRIMARY KEY NOT NULL, city TEXT NOT NULL, name TEXT NOT NULL,
  aliases_json TEXT NOT NULL, district TEXT NOT NULL, subdistrict TEXT,
  lat REAL NOT NULL CHECK(lat BETWEEN -90 AND 90), lng REAL NOT NULL CHECK(lng BETWEEN -180 AND 180),
  h3_res8 TEXT NOT NULL, h3_res9 TEXT NOT NULL, coordinate_source TEXT NOT NULL,
  verification_status TEXT NOT NULL CHECK(verification_status IN ('pending','verified','rejected')),
  catalog_version TEXT NOT NULL, UNIQUE(city, community_id)
);
CREATE TABLE rent_observations (
  observation_id TEXT PRIMARY KEY NOT NULL, city TEXT NOT NULL,
  source_id TEXT NOT NULL, source_listing_id TEXT NOT NULL, observed_at TEXT NOT NULL,
  batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
  community_id TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  area_sqm REAL CHECK(area_sqm > 0), monthly_rent REAL NOT NULL CHECK(monthly_rent > 0),
  coordinate_source TEXT, listing_status TEXT NOT NULL CHECK(listing_status IN ('active','inactive','unknown')),
  data_tier TEXT NOT NULL CHECK(data_tier IN ('observed','benchmark_seed')),
  FOREIGN KEY(city, community_id) REFERENCES community_catalog(city, community_id),
  UNIQUE(source_id, source_listing_id, observed_at)
);
CREATE TABLE unmatched_observations (
  unmatched_id TEXT PRIMARY KEY NOT NULL, batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
  source_id TEXT NOT NULL, source_listing_id TEXT NOT NULL, observed_at TEXT NOT NULL,
  normalized_payload_json TEXT NOT NULL, reason_code TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','matched','rejected')),
  community_id TEXT REFERENCES community_catalog(community_id), resolved_at TEXT,
  UNIQUE(source_id, source_listing_id, observed_at)
);
CREATE INDEX idx_obs_segment ON rent_observations(city, layout, rental_type, price_type, observed_at);
CREATE INDEX idx_obs_latest ON rent_observations(source_id, source_listing_id, observed_at DESC);
CREATE INDEX idx_catalog_city_cell ON community_catalog(city, h3_res8);
CREATE INDEX idx_unmatched_queue ON unmatched_observations(status, batch_id);
CREATE TABLE batch_observation_links (
  batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
  source_listing_id TEXT NOT NULL, observed_at TEXT NOT NULL,
  PRIMARY KEY(batch_id, source_listing_id, observed_at)
);
"""
RAW_TABLES = {"collection_batches", "community_catalog", "rent_observations",
              "unmatched_observations", "batch_observation_links"}
LAYOUTS = {"1br", "2br", "3br"}
RENTAL_TYPES = {"entire", "shared", "serviced_apartment"}
PRICE_TYPES = {"listing", "transaction"}
LISTING_STATES = {"active", "inactive", "unknown"}


class CatalogEntry(StrictModel):
    community_id: Identifier
    name: Name
    aliases: list[Name] = Field(default_factory=list)
    district: Name
    subdistrict: Name | None = None
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    coord_type: CoordType
    coordinate_source: Name
    verification_status: Literal["pending", "verified", "rejected"]
    catalog_version: Identifier


def _json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def normalize_name(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _identifier(value):
    # Batch and source IDs are contractual. Site listing IDs may use a wider URL-safe range.
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not value.isascii() or any(not (c.isalnum() or c in "-_.:") for c in value)):
        raise ValueError("INVALID_STABLE_ID")
    return value


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if isfinite(number) and number > 0 else None


def _enum(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _point(row, default):
    if row.get("lat") in (None, "") and row.get("lng") in (None, ""):
        return None, False
    try:
        coordinate_type = row.get("coord_type") or default
        if coordinate_type not in ("wgs84", "gcj02", "bd09"):
            raise ValueError
        if any(isinstance(row.get(key), bool) for key in ("lat", "lng")):
            raise ValueError
        return to_wgs84(Coordinates(lat=float(row["lat"]), lng=float(row["lng"])), coordinate_type), False
    except (KeyError, TypeError, ValueError, OverflowError):
        return None, True


def _item_key(source, listing, at):
    content = _json([source, listing, at])
    return hashlib.sha256(content.encode()).hexdigest()


class RawObservationStore:
    def __init__(self, path: Path, cities: CityConfigRegistry, sources: SourceRegistry):
        self.path = path.resolve()
        self.cities = cities
        self.sources = sources
        if "releases" in (part.casefold() for part in self.path.parts):
            raise ValueError("Raw observation storage must stay outside releases")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                # Keep schema creation and the table check in one writer transaction.
                for statement in RAW_DDL.split(";"):
                    if statement.strip() and "PRAGMA foreign_keys" not in statement:
                        db.execute(statement)
            elif tables != RAW_TABLES:
                raise ValueError("Not a WP1 raw observation database")
            db.commit()

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def read(self):
        with closing(self._connect()) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            yield db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def import_catalog(self, city, rows):
        config = self.cities[city]
        with self._write() as db:
            count = 0
            for raw in rows:
                entry = CatalogEntry.model_validate(raw)
                point = to_wgs84(Coordinates(lat=entry.lat, lng=entry.lng), entry.coord_type)
                if not config.contains_point(point):
                    raise ValueError("CATALOG_OUTSIDE_SERVICE_AREA")
                before = db.execute("SELECT * FROM community_catalog WHERE community_id=?", (entry.community_id,)).fetchone()
                if before and (
                    before["city"] != city or
                    ((before["lat"], before["lng"]) != (point.lat, point.lng)
                     and (entry.verification_status != "verified" or entry.catalog_version == before["catalog_version"]))
                ):
                    raise ValueError("Catalog coordinate changes require a new verified version")
                db.execute(
                    """INSERT INTO community_catalog VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(community_id) DO UPDATE SET name=excluded.name, aliases_json=excluded.aliases_json,
                       district=excluded.district, subdistrict=excluded.subdistrict, lat=excluded.lat, lng=excluded.lng,
                       h3_res8=excluded.h3_res8, h3_res9=excluded.h3_res9, coordinate_source=excluded.coordinate_source,
                       verification_status=excluded.verification_status, catalog_version=excluded.catalog_version""",
                    (entry.community_id, city, entry.name, _json(entry.aliases), entry.district, entry.subdistrict,
                     point.lat, point.lng, h3.latlng_to_cell(point.lat, point.lng, 8), h3.latlng_to_cell(point.lat, point.lng, 9),
                     entry.coordinate_source, entry.verification_status, entry.catalog_version),
                )
                count += 1
        return count

    def import_pilot_batch(self, spec: CollectionBatch, raw_bytes: bytes, read_rows, *, now=None):
        """Keep local list samples outside the complete-batch aggregation path."""
        if spec.status != "partial":
            raise ValueError("PILOT_BATCH_MUST_BE_PARTIAL")
        now = parse_instant(now or datetime.now(timezone.utc))
        city = self.cities[spec.city]
        self.sources.require_local(spec.source_id, local_day(now, city))
        self.sources.require_local(spec.source_id, local_day(spec.started_at, city))
        return self.import_batch(spec, raw_bytes, read_rows, now=now, _pilot=True)

    def import_batch(self, spec: CollectionBatch, raw_bytes: bytes, read_rows, *, now=None, _pilot=False):
        """Persist a complete input or retry an append-only partial input in one transaction."""
        now = parse_instant(now or datetime.now(timezone.utc))
        if spec.started_at > now or (spec.finished_at and spec.finished_at > now):
            raise ValueError("BATCH_TIMESTAMP_IN_FUTURE")
        config, source = self.cities[spec.city], self.sources[spec.source_id]
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if spec.input_sha256 is not None and digest != spec.input_sha256:
            raise ValueError("INPUT_SHA256_MISMATCH")
        scopes = sorted([item.model_dump() for item in spec.declared_scopes], key=lambda row: tuple(row.values()))
        batch = (
            spec.batch_id, spec.source_id, spec.city, spec.window_from.isoformat(), spec.window_to.isoformat(),
            _json(scopes), timestamp(spec.started_at), timestamp(spec.finished_at) if spec.finished_at else None, spec.status, digest,
        )
        with self._write() as db:
            previous = db.execute("SELECT * FROM collection_batches WHERE batch_id=?", (spec.batch_id,)).fetchone()
            if previous:
                if tuple(previous) == batch:
                    return {"batch_id": spec.batch_id, "status": spec.status, "matched": 0, "unmatched": 0, "replayed": True}
                if tuple(previous)[:7] != batch[:7] or previous["status"] in ("complete", "rejected"):
                    raise ValueError("BATCH_IDENTITY_OR_FINAL_STATE_CHANGED")
                if digest != previous["input_sha256"] and not _is_append(raw_bytes, previous["input_sha256"]):
                    raise ValueError("PARTIAL_BATCH_INPUT_MUST_BE_APPEND_ONLY")
                if previous["status"] == "partial" and spec.status == "pending":
                    raise ValueError("BATCH_STATUS_CANNOT_MOVE_BACKWARD")
                db.execute(
                    "UPDATE collection_batches SET finished_at=?, status=?, input_sha256=? WHERE batch_id=?",
                    (*batch[7:], spec.batch_id),
                )
            else:
                db.execute("INSERT INTO collection_batches VALUES(?,?,?,?,?,?,?,?,?,?)", batch)
            stats = {"batch_id": spec.batch_id, "status": spec.status, "matched": 0, "unmatched": 0, "replayed": False}
            if spec.status != "rejected":
                catalog = _Catalog(db, spec.city, config.rent_collection.catalog_match_max_m)
                for row in read_rows(raw_bytes):
                    matched = self._ingest(db, spec, row, catalog, config, source.default_coord_type, now, pilot=_pilot)
                    stats["matched" if matched else "unmatched"] += 1
            return stats

    @staticmethod
    def _ingest(db, spec, row, catalog, config, default_coord_type, now, *, pilot=False):
        if row.get("city", spec.city) != spec.city or row.get("source_id", spec.source_id) != spec.source_id:
            raise ValueError("OBSERVATION_BATCH_IDENTITY_MISMATCH")
        listing = _identifier(row.get("source_listing_id"))
        observed = parse_instant(row.get("observed_at"))
        if (observed > now or observed < spec.started_at or
                (spec.finished_at is not None and observed > spec.finished_at)):
            raise ValueError("OBSERVATION_OUTSIDE_BATCH_TIMESTAMPS")
        if not spec.contains(local_day(observed, config)):
            raise ValueError("OBSERVATION_OUTSIDE_SAMPLING_WINDOW")
        at = timestamp(observed)
        key = _item_key(spec.source_id, listing, at)
        layout = _enum(row.get("layout"), LAYOUTS)
        rental = _enum(row.get("rental_type"), RENTAL_TYPES)
        price = _enum(row.get("price_type"), PRICE_TYPES)
        status = _enum(row.get("listing_status"), LISTING_STATES) or "unknown"
        rent, area = _positive(row.get("monthly_rent")), _positive(row.get("area_sqm"))
        seed = "benchmark_seed" in (spec.source_id, row.get("source"), row.get("data_tier"))
        if row.get("data_tier") not in (None, "", "observed", "benchmark_seed"):
            raise ValueError("INVALID_OBSERVATION_DATA_TIER")
        tier = "benchmark_seed" if seed else "observed"
        point, invalid_point = _point(row, default_coord_type)
        outside = point is not None and not config.contains_point(point)
        place = None if invalid_point or outside else catalog.match(row, point)
        district = place["district"] if place else row.get("district")
        possible = [
            scope.model_dump() for scope in spec.declared_scopes
            if all(expected is None or expected == actual for expected, actual in zip(
                (district or None, layout, rental, price), (scope.district, *scope.key), strict=True,
            ))
        ]
        if not possible and all((district, layout, rental, price)):
            raise ValueError("OBSERVATION_OUTSIDE_DECLARED_SCOPE")
        # Missing/untrusted scope is retained only as the declared possibilities for this file.
        reason = (
            "UNKNOWN_RENT_SCOPE" if not all((layout, rental, price)) else
            "INVALID_COORDINATES" if invalid_point else "OUTSIDE_SERVICE_AREA" if outside else
            "UNMATCHED_COMMUNITY" if place is None else "INVALID_MONTHLY_RENT" if rent is None else None
        )
        _remember_batch(db, spec.batch_id, listing, at)
        if reason is None:
            values = (key, spec.city, spec.source_id, listing, at, spec.batch_id, place["community_id"],
                      layout, rental, price, area, rent, place["coordinate_source"], status, tier)
            _matched(db, values, timestamp(now))
            return True
        payload = {
            "layout": layout, "rental_type": rental, "price_type": price, "monthly_rent": rent, "area_sqm": area,
            "listing_status": status, "data_tier": tier, "possible_scopes": possible or [scope.model_dump() for scope in spec.declared_scopes],
            "point": {"lat": point.lat, "lng": point.lng} if point is not None and not outside else None,
        }
        # A normalized public name is needed to resolve pending local rows after a later catalog import.
        if pilot:
            for field in ("community_name", "district"):
                label = row.get(field)
                if (isinstance(label, str) and re.fullmatch(r"[\w·()（）\- ]{1,128}", label)
                        and not re.search(r"\d{7}|联系|微信|电话", re.sub(r"\W|_", "", label))):
                    payload[field] = label
        previous = db.execute("SELECT normalized_payload_json, reason_code, status FROM unmatched_observations WHERE unmatched_id=?", (key,)).fetchone()
        if previous:
            original = json.loads(previous["normalized_payload_json"])
            original.pop("possible_scopes")
            check = {name: value for name, value in payload.items() if name != "possible_scopes"}
            if previous["status"] == "pending" and (original != check or previous["reason_code"] != reason):
                raise ValueError("CONFLICTING_OBSERVATION_WITH_SAME_SOURCE_ID_AND_TIME")
            return previous["status"] == "matched"
        if db.execute("SELECT 1 FROM rent_observations WHERE observation_id=?", (key,)).fetchone():
            return True
        db.execute(
            """INSERT INTO unmatched_observations
               VALUES (?,?,?,?,?,?,?,'pending',NULL,NULL)""",
            (key, spec.batch_id, spec.source_id, listing, at, _json(payload), reason),
        )
        return False

    def resolve(self, unmatched_id, community_id, *, corrections=None, now=None):
        now = parse_instant(now or datetime.now(timezone.utc))
        corrections = corrections or {}
        if corrections.keys() - {"layout", "rental_type", "price_type", "monthly_rent", "area_sqm", "listing_status"}:
            raise ValueError("Unsupported observation correction")
        with self._write() as db:
            row = db.execute(
                """SELECT u.*, b.city, b.declared_scopes_json FROM unmatched_observations u
                   JOIN collection_batches b USING(batch_id) WHERE unmatched_id=? AND u.status='pending'""",
                (unmatched_id,),
            ).fetchone()
            place = db.execute("SELECT * FROM community_catalog WHERE community_id=? AND verification_status='verified'", (community_id,)).fetchone()
            if not row or not place or row["city"] != place["city"] or parse_instant(row["observed_at"]) > now:
                raise ValueError("A pending observation and verified same-city community are required")
            data = {**json.loads(row["normalized_payload_json"]), **corrections}
            layout, rental, price, status = (
                _enum(data.get(key), enum) for key, enum in
                (("layout", LAYOUTS), ("rental_type", RENTAL_TYPES), ("price_type", PRICE_TYPES), ("listing_status", LISTING_STATES))
            )
            rent, area = _positive(data["monthly_rent"]), _positive(data["area_sqm"])
            if not all((layout, rental, price, status, rent)) or not any(
                (scope["district"], scope["layout"], scope["rental_type"], scope["price_type"])
                == (place["district"], layout, rental, price)
                for scope in json.loads(row["declared_scopes_json"])
            ):
                raise ValueError("Resolution needs valid statistics inside the declared scope")
            _matched(db, (unmatched_id, row["city"], row["source_id"], row["source_listing_id"], row["observed_at"],
                          row["batch_id"], community_id, layout, rental, price, area, rent,
                          place["coordinate_source"], status, data["data_tier"]), timestamp(now))
            db.execute(
                "UPDATE unmatched_observations SET status='matched', community_id=?, resolved_at=? WHERE unmatched_id=?",
                (community_id, timestamp(now), unmatched_id),
            )


def _remember_batch(db, batch_id, listing, at):
    db.execute("INSERT OR IGNORE INTO batch_observation_links VALUES(?,?,?)", (batch_id, listing, at))


def _matched(db, values, processed_at):
    previous = db.execute("SELECT * FROM rent_observations WHERE observation_id=?", (values[0],)).fetchone()
    if previous:
        fields = tuple(previous)
        if fields[:5] != values[:5] or fields[6:] != values[6:]:
            raise ValueError("CONFLICTING_OBSERVATION_WITH_SAME_SOURCE_ID_AND_TIME")
        return
    db.execute("INSERT INTO rent_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
    db.execute(
        """UPDATE unmatched_observations SET status='matched', community_id=?, resolved_at=?
           WHERE unmatched_id=? AND status='pending'""",
        (values[6], processed_at, values[0]),
    )


def _is_append(raw_bytes, original_digest):
    sha = hashlib.sha256()
    if sha.hexdigest() == original_digest:
        return True
    for line in raw_bytes.splitlines(keepends=True):
        if line.endswith(b"\n"):
            # A completed last JSONL row may not have had its newline at checkpoint time.
            prior = sha.copy()
            prior.update(line.rstrip(b"\r\n"))
            if prior.hexdigest() == original_digest:
                return True
        sha.update(line)
        if sha.hexdigest() == original_digest:
            return True
    return False


_SECTION = re.compile(r"(?:第?[〇零一二三四五六七八九十百0-9]+期|[东西南北中a-z]区)")


def _sections(name):
    return _SECTION.findall(normalize_name(name))


class _Catalog:
    """Pending names constrain uniqueness. Suggestions never enter statistics."""

    def __init__(self, db, city, max_m):
        self.by_id, self.by_name, self.by_base = {}, defaultdict(dict), defaultdict(dict)
        self.max_m = max_m
        for row in db.execute("SELECT * FROM community_catalog WHERE city=? AND verification_status!='rejected'", (city,)):
            key = row["community_id"]
            self.by_id[key] = row
            for name in (row["name"], *json.loads(row["aliases_json"])):
                if _sections(name) != _sections(row["name"]):
                    continue
                norm = normalize_name(name)
                self.by_name[row["district"], norm][key] = row
                self.by_base[row["district"], _SECTION.sub("", norm)][key] = row

    def _near(self, place, point):
        return point is None or distance_km(
            point, Point(lat=place["lat"], lng=place["lng"]),
        ) * 1000 <= self.max_m

    def classify(self, row, point):
        identity = row.get("community_id")
        district, name = row.get("district"), row.get("community_name")
        name = normalize_name(name) if isinstance(name, str) else ""
        if not isinstance(district, str):
            district = ""
        exact = self.by_name.get((district, name), {})
        def compatible(place):
            return (not row.get("subdistrict") or not place["subdistrict"]
                    or row["subdistrict"] == place["subdistrict"])
        if identity:
            place = self.by_id.get(identity) if isinstance(identity, str) else None
            if (place and place["verification_status"] == "verified"
                    and compatible(place) and (not district or district == place["district"])
                    and (not name or identity in self.by_name.get((place["district"], name), {}))
                    and self._near(place, point)):
                return "L2", (identity,)
            return "L4", ()
        nearby = [key for key, place in exact.items() if compatible(place) and self._near(place, point)]
        if len(nearby) == 1 and exact[nearby[0]]["verification_status"] == "verified":
            key = nearby[0]
            primary = normalize_name(exact[key]["name"]) == name
            return ("L1" if primary and len(exact) == 1 else "L2"), (key,)
        if not exact and name and point:
            # Only suggest the same development with compatible phase and locality.
            candidates = self.by_base.get((district, _SECTION.sub("", name)), {})
            possible = tuple(sorted(
                key for key, place in candidates.items() if self._near(place, point)
                and (not row.get("subdistrict") or row["subdistrict"] == place["subdistrict"])
                and (not _sections(name) or not _sections(place["name"]) or _sections(name) == _sections(place["name"]))
            ))
            if possible:
                return "L3", possible
        return "L4", tuple(sorted(nearby))

    def match(self, row, point):
        level, keys = self.classify(row, point)
        return self.by_id[keys[0]] if level in {"L1", "L2"} else None
