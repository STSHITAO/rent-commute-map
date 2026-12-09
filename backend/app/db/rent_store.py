"""Legacy development statistics. Production snapshots use release_reader."""

import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..config.city_config import CityId

DEFAULT_DB = Path(__file__).resolve().parents[3] / "data" / "processed" / "rent_map.db"
City = CityId
RoomType = Literal["1br", "2br", "3br"]
DataTier = Literal["scraped", "open_dataset", "benchmark_seed"]

MONTH_CHECK = "CHECK (snapshot_month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' AND substr(snapshot_month,6,2) BETWEEN '01' AND '12')"
RENT_COLUMNS = f"""
    snapshot_month TEXT NOT NULL {MONTH_CHECK},
    room_type TEXT NOT NULL CHECK (room_type IN ('1br','2br','3br')),
    rent_median REAL NOT NULL CHECK (rent_median BETWEEN 500 AND 50000),
    rent_p25 REAL NOT NULL CHECK (rent_p25 BETWEEN 500 AND rent_median),
    rent_p75 REAL NOT NULL CHECK (rent_p75 BETWEEN rent_median AND 50000),
    sample_count INTEGER NOT NULL CHECK (sample_count > 0),
    data_tier TEXT NOT NULL CHECK (data_tier IN ('scraped','open_dataset','benchmark_seed')),
    updated_at TEXT NOT NULL
"""
CITY_COLUMN = "city TEXT NOT NULL"
POINT_COLUMNS = """
    lat REAL NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lng REAL NOT NULL CHECK (lng BETWEEN -180 AND 180)
"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS communities (
    community_id TEXT PRIMARY KEY NOT NULL,
    {CITY_COLUMN},
    name TEXT NOT NULL,
    district TEXT NOT NULL,
    subdistrict TEXT NOT NULL,
    {POINT_COLUMNS},
    h3_res8 TEXT NOT NULL,
    h3_res9 TEXT NOT NULL,
    nearest_station_id TEXT NOT NULL,
    nearest_station_name TEXT NOT NULL,
    metro_walk_min REAL NOT NULL CHECK (metro_walk_min >= 0)
);
CREATE TABLE IF NOT EXISTS community_rent_snapshots (
    community_id TEXT NOT NULL REFERENCES communities(community_id),
    {RENT_COLUMNS},
    PRIMARY KEY (community_id, snapshot_month, room_type, data_tier)
);
CREATE TABLE IF NOT EXISTS coarse_grid_snapshots (
    {CITY_COLUMN},
    h3_cell TEXT NOT NULL,
    center_lat REAL NOT NULL CHECK (center_lat BETWEEN -90 AND 90),
    center_lng REAL NOT NULL CHECK (center_lng BETWEEN -180 AND 180),
    district TEXT NOT NULL,
    community_count INTEGER NOT NULL CHECK (community_count > 0),
    is_smoothed INTEGER NOT NULL CHECK (is_smoothed IN (0,1)),
    {RENT_COLUMNS},
    PRIMARY KEY (city, snapshot_month, room_type, data_tier, h3_cell)
);
CREATE TABLE IF NOT EXISTS coarse_station_snapshots (
    {CITY_COLUMN},
    station_id TEXT NOT NULL,
    station_name TEXT NOT NULL,
    {POINT_COLUMNS},
    community_count INTEGER NOT NULL CHECK (community_count > 0),
    {RENT_COLUMNS},
    PRIMARY KEY (city, snapshot_month, room_type, data_tier, station_id)
);
CREATE INDEX IF NOT EXISTS idx_communities_grid ON communities(city, h3_res8);
CREATE INDEX IF NOT EXISTS idx_communities_station ON communities(city, nearest_station_id);
CREATE INDEX IF NOT EXISTS idx_communities_res9 ON communities(city, h3_res9);
CREATE INDEX IF NOT EXISTS idx_community_rents_period
    ON community_rent_snapshots(snapshot_month, data_tier, room_type, community_id);
CREATE INDEX IF NOT EXISTS idx_grid_room ON coarse_grid_snapshots(city, room_type, snapshot_month, data_tier);
CREATE INDEX IF NOT EXISTS idx_station_room ON coarse_station_snapshots(city, room_type, snapshot_month, data_tier);
"""

RENT_FIELDS = (
    "snapshot_month", "room_type", "rent_median", "rent_p25", "rent_p75",
    "sample_count", "data_tier", "updated_at",
)
COMMUNITY_FIELDS = (
    "community_id", "city", "name", "district", "subdistrict", "lat", "lng",
    "h3_res8", "h3_res9", "nearest_station_id", "nearest_station_name", "metro_walk_min",
)
GRID_FIELDS = (
    "city", "h3_cell", "center_lat", "center_lng", "district", "community_count", "is_smoothed",
    *RENT_FIELDS,
)
STATION_FIELDS = (
    "city", "station_id", "station_name", "lat", "lng", "community_count", *RENT_FIELDS,
)


@dataclass(frozen=True)
class SnapshotData:
    communities: Sequence[dict]
    rents: Sequence[dict]
    grids: Sequence[dict]
    stations: Sequence[dict]


@dataclass(frozen=True)
class RentSnapshot:
    connection: sqlite3.Connection
    city: str
    room_type: str
    month: str
    data_tier: str

    def grids(self) -> list[dict]:
        return self._coarse_rows("coarse_grid_snapshots", "h3_cell")

    def stations(self) -> list[dict]:
        return self._coarse_rows("coarse_station_snapshots", "station_id")

    def _coarse_rows(self, table: str, order: str) -> list[dict]:
        return [
            dict(row)
            for row in self.connection.execute(
                f"""SELECT * FROM {table}
                    WHERE city=? AND room_type=? AND snapshot_month=? AND data_tier=?
                    ORDER BY {order}""",
                (self.city, self.room_type, self.month, self.data_tier),
            )
        ]

    def communities(self, cells: Sequence[str] | None = None) -> list[dict]:
        if cells is not None and not cells:
            return []
        predicate = "" if cells is None else f"AND c.h3_res8 IN ({','.join('?' for _ in cells)})"
        values = (self.city, self.room_type, self.month, self.data_tier, *(cells or ()))
        return [
            dict(row)
            for row in self.connection.execute(
                f"""SELECT c.*, r.room_type, r.rent_median, r.rent_p25, r.rent_p75,
                           r.sample_count, r.data_tier, r.snapshot_month, r.updated_at
                    FROM community_rent_snapshots r JOIN communities c USING(community_id)
                    WHERE c.city=? AND r.room_type=? AND r.snapshot_month=? AND r.data_tier=?
                          {predicate}
                    ORDER BY c.community_id""",
                values,
            )
        ]


class RentStore:
    def __init__(self, path: Path = DEFAULT_DB):
        self.path = Path(path)
        if "releases" in (part.casefold() for part in self.path.resolve().parts):
            raise ValueError("Legacy demo storage cannot open a production release")

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        path = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        db = sqlite3.connect(path, uri=read_only, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='collection_batches'").fetchone():
                raise ValueError("Legacy demo storage cannot write the raw observation database")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='community_rent_snapshots'").fetchone():
                columns = {row[1] for row in db.execute("PRAGMA table_info(community_rent_snapshots)")}
                if columns != {"community_id", *RENT_FIELDS}:
                    raise ValueError("Legacy demo storage cannot write a production aggregate database")
            db.executescript(SCHEMA)

    def replace_snapshots(self, scopes: Iterable[tuple[str, str, str]], data: SnapshotData) -> None:
        """Atomically replace complete (city, month, tier) input cohorts."""
        self.initialize()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for city, month, tier in sorted(set(scopes)):
                for table in ("coarse_grid_snapshots", "coarse_station_snapshots"):
                    db.execute(
                        f"DELETE FROM {table} WHERE city=? AND snapshot_month=? AND data_tier=?",
                        (city, month, tier),
                    )
                db.execute(
                    """DELETE FROM community_rent_snapshots
                       WHERE snapshot_month=? AND data_tier=? AND community_id IN
                           (SELECT community_id FROM communities WHERE city=?)""",
                    (month, tier, city),
                )
            # Community positions are canonical once created. All monthly cohorts share them.
            self._insert(db, "communities", COMMUNITY_FIELDS, data.communities, immutable=True)
            for community in data.communities:
                stored = db.execute(
                    "SELECT * FROM communities WHERE community_id=?", (community["community_id"],)
                ).fetchone()
                if any(community[field] != stored[field] for field in COMMUNITY_FIELDS):
                    raise ValueError("A community location changed during import; rerun this cohort.")
            self._insert(db, "community_rent_snapshots", ("community_id", *RENT_FIELDS), data.rents)
            self._insert(db, "coarse_grid_snapshots", GRID_FIELDS, data.grids)
            self._insert(db, "coarse_station_snapshots", STATION_FIELDS, data.stations)
            db.execute(
                """DELETE FROM communities
                   WHERE NOT EXISTS (SELECT 1 FROM community_rent_snapshots r
                                     WHERE r.community_id=communities.community_id)"""
            )

    @staticmethod
    def _insert(db, table, fields, data, *, immutable=False):
        columns = ",".join(fields)
        placeholders = ",".join("?" for _ in fields)
        collision = " ON CONFLICT(community_id) DO NOTHING" if immutable else ""
        db.executemany(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}){collision}",
            (tuple(row[field] for field in fields) for row in data),
        )

    def locations(self, cities: Iterable[str]) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        rows = {}
        with closing(self._connect(read_only=True)) as db:
            for city in sorted(set(cities)):
                rows.update(
                    (row["community_id"], dict(row))
                    for row in db.execute("SELECT * FROM communities WHERE city=?", (city,))
                )
        return rows

    @contextmanager
    def snapshot(self, city: str, room_type: str) -> Iterator[RentSnapshot | None]:
        """Select one coherent cohort, preferring observed data over benchmark seeds."""
        if not self.path.is_file():
            yield None
            return
        with closing(self._connect(read_only=True)) as db, db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT snapshot_month, data_tier FROM coarse_grid_snapshots
                   WHERE city=? AND room_type=?
                   ORDER BY (data_tier = 'benchmark_seed'), snapshot_month DESC,
                            (data_tier = 'open_dataset')
                   LIMIT 1""",
                (city, room_type),
            ).fetchone()
            yield RentSnapshot(db, city, room_type, *row) if row else None

    def counts(self, city: str) -> dict[str, int]:
        with closing(self._connect(read_only=True)) as db:
            return {
                "grids": db.execute(
                    "SELECT COUNT(DISTINCT h3_cell) FROM coarse_grid_snapshots WHERE city=?", (city,)
                ).fetchone()[0],
                "stations": db.execute(
                    "SELECT COUNT(DISTINCT station_id) FROM coarse_station_snapshots WHERE city=?", (city,)
                ).fetchone()[0],
                "communities": db.execute(
                    "SELECT COUNT(*) FROM communities WHERE city=?", (city,)
                ).fetchone()[0],
                "snapshots": db.execute(
                    """SELECT COUNT(*) FROM community_rent_snapshots
                       JOIN communities USING(community_id) WHERE city=?""", (city,)
                ).fetchone()[0],
            }
