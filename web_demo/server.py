"""Loopback-only browser UI for the research API. Never mount in the release app."""

from pathlib import Path

import numpy as np
from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter

from backend.app.demo import _city, _quoted, create_demo_app, select_rows
from backend.app.demo_data import DATA
from backend.collection import rent_index
from backend.app.engine.moving_baseline import current_baseline, theoretical_rent
from backend.app.engine.optimizer import FullCohortOptimizer
from backend.app.schemas.demo import DemoRequest, DemoScheme
from backend.app.schemas.optimize import Baseline, PointInput
from .reach import explain, nearest_access
from . import lookup
from .price_views import PriceViews
from .auto_queue import Queue
from backend.app.schemas.optimize_output import _scheme

STATIC = Path(__file__).resolve().parent / "static"
items = TypeAdapter(list[DemoScheme])
views = PriceViews()
queue = Queue()
app = create_demo_app(price_view=views, on_close=queue.close)


@app.get("/preview/network/{city}", include_in_schema=False)
def network(city: str, release_id: str):
    graph = _city(app.state.demo, city, release_id).graph
    edges = set()
    for (u, v), edge in graph.edges.items():
        if edge.kind == "ride":
            a, b = graph.states[u], graph.states[v]
            edges.add((a.line_id, *sorted((a.station_id, b.station_id))))
    return {
        "stations": {
            s.station_id: {"lat": s.point.lat, "lng": s.point.lng, "name": s.name} for s in graph.stations
        },
        "edges": sorted(edges),
    }


@app.get("/preview/streets/{city}", include_in_schema=False)
def streets(city: str, release_id: str):
    _city(app.state.demo, city, release_id)
    path = DATA / "web-map" / f"{city}.json"
    if not path.is_file():
        return {"type": "FeatureCollection", "features": []}
    return FileResponse(path, media_type="application/geo+json")


@app.get("/preview/landmarks/{city}", include_in_schema=False)
def landmarks(city: str, release_id: str):
    _city(app.state.demo, city, release_id)
    path = DATA / "web-map" / f"near-{city}.json"
    if not path.is_file():
        return []
    return FileResponse(path, media_type="application/json")


@app.post("/preview/access/{city}", include_in_schema=False)
def access(city: str, release_id: str, body: PointInput):
    data = _city(app.state.demo, city, release_id)
    point = body.as_wgs84()
    if not data.cfg.contains_point(point):
        return {"inside": False}
    return {"inside": True, **nearest_access(data, point)}


@app.post("/preview/explain", include_in_schema=False)
def explain_request(body: DemoRequest, rent_version: str | None = None):
    city, works = priced_context(body, rent_version)
    try:
        return explain(city, body, works)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "CHECK_CONSTRAINTS") from exc


def context(body):
    city = _city(app.state.demo, body.city, body.release_id)
    works = [w.as_wgs84() for w in body.ordered_workplaces]
    if not all(city.cfg.contains_point(p) for p in works):
        raise HTTPException(422, "OUTSIDE_SERVICE_AREA")
    return city, works


def priced_context(body, rent_version):
    city, works = context(body)
    if body.price_mode == "community_mean":
        city = views(city, body.rental_type, rent_version)
    return city, works


@app.post("/preview/auto-prices", include_in_schema=False)
def start_lookup(body: DemoRequest, request: Request):
    lookup.require_local_request(request)
    city, works = context(body)
    result = lookup.shortlist(body, city, works)
    index = {r["community_id"]: r for r in rent_index.sync(city, body.rental_type)}
    token = queue.start(city.cfg, body.rental_type, result["items"], index=index)
    return dict(token=token, reachable=result["reachable"], missing=result["no_price"], **queue.status(token))


@app.post("/preview/auto-prices/{token}", include_in_schema=False)
def poll_lookup(token: str, request: Request):
    lookup.require_local_request(request)
    status = queue.status(token)
    if status is None:
        raise HTTPException(410, "SEARCH_ENDED")
    return status


@app.post("/preview/auto-prices/{token}/cancel", include_in_schema=False)
def cancel_lookup(token: str, request: Request):
    lookup.require_local_request(request)
    queue.cancel(token)
    return {"running": False}


@app.post("/preview/commute-prices", include_in_schema=False)
def commute_prices(body: DemoRequest, rent_version: str | None = None):
    city, works = context(body)
    return lookup.preview(body, city, works, views(city, body.rental_type, rent_version))


@app.post("/preview/commute-prices/{community_id}", include_in_schema=False)
def check_price(community_id: str, body: DemoRequest, request: Request):
    return lookup.check_one(request, body, *context(body), community_id)


@app.post("/preview/candidates", include_in_schema=False)
def candidates(body: DemoRequest, rent_version: str | None = None):
    """Expand the list on demand with the same eligibility, optimizer and cost display as /optimize."""
    city, works = priced_context(body, rent_version)
    homes, quotes, _, _ = select_rows(
        city, body.layout, body.rental_type, body.price_type, body.price_mode, body.min_samples
    )
    baseline = Baseline(current_home=current_baseline(body, city.cfg, city.routing, works))
    try:
        solver = FullCohortOptimizer(
            body, list(homes.values()), city.routing, works, current=baseline.current_home
        )
        evaluation = solver.evaluate(solver.limits)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "CHECK_CONSTRAINTS") from exc
    if evaluation.failed.any():
        raise HTTPException(503, "PARTIAL_ROUTING")
    rows = [
        _quoted(_scheme(body, solver._ranked(int(i), evaluation), baseline), quotes)
        for i in np.flatnonzero(evaluation.feasible)
    ]
    return Response(items.dump_json(rows), media_type="application/json")


@app.post("/preview/reference", include_in_schema=False)
def reference(body: DemoRequest):
    """A separate, indicative rent comparison for a specific unit. Never use this for moving savings."""
    if body.layout == "any" or body.price_mode == "area_only":
        return None
    city, works = context(body)
    homes, _, _, _ = select_rows(city, body.layout, body.rental_type, body.price_type, "observed", 6)
    return theoretical_rent(body, city.cfg, list(homes.values()), works)


app.mount("/", StaticFiles(directory=STATIC, html=True), name="preview")
