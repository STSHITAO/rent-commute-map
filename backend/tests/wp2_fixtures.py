"""Small local fixtures shared by WP2's independent regressions."""

from dataclasses import dataclass
from datetime import date, datetime, timezone

import h3
import numpy as np

from backend.app.config.city_config import CityConfig, CityConfigRegistry
from backend.app.db.release_reader import RentUnit, TrafficVersions
from backend.app.engine.interfaces import FareQuote, RouteOption, RouteResult
from backend.app.engine.metro_provider import MetroNetwork, Station
from backend.app.engine.optimizer import CandidateCommunity
from backend.app.schemas.optimize import Coverage, OptimizeRequest
from backend.app.services.geo import Point


CITY = "hangzhou_fixture"
TODAY = date(2026, 12, 9)


def point(km=0, lat=30):
    return Point(lat=lat, lng=120 + km / 96.3)


def city_config():
    original = CityConfigRegistry.load()["nanjing"].model_dump()
    original.update(
        city_id=CITY, display_name="第三城夹具",
        service_area={
            "kind": "bbox", "status": "verified", "west_lng": 119, "east_lng": 121,
            "south_lat": 29, "north_lat": 31,
        },
        open_layouts=["1br", "2br"],
    )
    return CityConfig.model_validate(original)


def workplace(uid="A", at=None, limit=60, days=22, value=0):
    at = point() if at is None else at
    return {
        "workplace_id": uid, "name": f"Workplace {uid}", "lat": at.lat, "lng": at.lng, "coord_type": "wgs84",
        "max_commute_minutes": limit, "commuting_days_per_month": days, "time_value_yuan_per_hour": value,
    }


def request_body(*works, **updates):
    return {
        "city": CITY, "mode_type": "couple" if len(works) == 2 else "single", "commute_mode": "metro",
        "workplaces": list(works) or [workplace()], "layout": "2br", "max_monthly_rent": 8000,
        **updates,
    }


def request_model(*works, **updates):
    return OptimizeRequest.model_validate(request_body(*works, **updates))


def home(identifier, rent, at=None):
    at = point() if at is None else at
    return CandidateCommunity(
        id=identifier, name=identifier, district="Fixture", point=at, rent=rent,
        h3_cell=h3.latlng_to_cell(at.lat, at.lng, 8), rent_p25=rent - 1, rent_p75=rent + 1,
        independent_sample_count=6, observed_from=date(2026, 12, 1), observed_to=date(2026, 12, 8),
    )


def route(minutes, fare_fen=300, walk=3):
    fare = FareQuote(fare_fen, "verified" if fare_fen is not None else "unknown")
    return RouteResult("ok", RouteOption("fixture", "metro", minutes, walk, 1, fare, "static_estimate"))


class TablePlanner:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def evaluate_many(self, homes, work, *, max_home_walk_minutes, max_commute_minutes, safe_pruning=True):
        self.calls.append((tuple(homes), work, max_home_walk_minutes, max_commute_minutes))
        return [self.routes.get((home, work), RouteResult("unreachable")) for home in homes]


def network(points, edges):
    durations = np.full((len(points), len(points)), np.inf)
    np.fill_diagonal(durations, 0)
    for (board, alight), minutes in edges.items():
        durations[board, alight] = minutes
    durations.flags.writeable = False
    return MetroNetwork(
        CITY, tuple(Station(f"S{index:02d}", f"Station {index}", at) for index, at in enumerate(points)),
        durations, {},
    )


@dataclass
class SnapshotFixture:
    rows: tuple[CandidateCommunity, ...]
    network: MetroNetwork | None = None
    observed_to: date = date(2026, 12, 8)
    release_id = "fixture-release"
    algorithm_version = "fixture-wp2"

    @property
    def units(self):
        return (RentUnit(
            city=CITY, layout="2br", rental_type="entire", price_type="listing", rent_version="r1",
            observed_from=self.observed_to, observed_to=self.observed_to, published_at=datetime(2026, 12, 9, tzinfo=timezone.utc),
            approved_source_ids=frozenset({"fixture"}), accepted=True,
            coverage=Coverage(qualified_communities=len(self.rows), eligible_stations=2, covered_stations=2),
        ),)

    def pin(self):
        return self

    def metro_network(self, city):
        return self.network if city == CITY else None

    def traffic_versions(self, city):
        return TrafficVersions(metro="m1", fare="f1", access="a1")

    def candidates(self, unit):
        assert unit.city == CITY and unit.rent_version == "r1"
        return self.rows

    def heatmap(self, unit):
        return [], []
