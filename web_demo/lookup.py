"""Interactive price checks only for public, commute-reachable compounds in this demo."""

from urllib.parse import urlsplit

from fastapi import HTTPException

from backend.app.config.source_registry import SourceRegistry
from backend.app.engine.interfaces import RoutingUnavailable
from backend.collection import name_search as ns
from backend.collection.targeting import reachable
from backend.collection.target_quotes import include_quotes


def shortlist(body, city, works):
    if (
        body.price_type != "listing"
        or body.rental_type not in {"shared", "entire"}
        or body.price_mode != "community_mean"
    ):
        raise HTTPException(422, "CHECK_PRICE_BASIS")
    try:
        return reachable(city, body, works)
    except RoutingUnavailable as exc:
        raise HTTPException(503, "PARTIAL_ROUTING") from exc


def preview(body, city, works, view):
    result = shortlist(body, city, works)
    registry = SourceRegistry.load()
    result["providers"] = {s: registry.get(s).provider for s in ns.sources(body.city, body.rental_type)}
    unit = view.mean_groups.get(("any", body.rental_type, "listing"), {})
    for row in result["items"]:
        cid = row["community_id"]
        if cid in getattr(view, "auto_quotes", {}):
            row["lookup"] = view.auto_quotes[cid]
        h = unit.get(cid)
        row.update(mean=h.rent if h else None, n=h.independent_sample_count if h else 0)
    return result


def require_local_request(request):
    origin = urlsplit(request.headers.get("origin", ""))
    if (
        request.url.hostname not in ("127.0.0.1", "localhost")
        or origin.netloc != request.url.netloc
        or origin.scheme != request.url.scheme
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
    ):
        raise HTTPException(403, "LOOPBACK_ONLY")


def check_one(request, body, city, works, community_id):
    require_local_request(request)
    items = shortlist(body, city, works)["items"]
    row = next((x for x in items if x["community_id"] == community_id and x["searchable"]), None)
    if not row:
        raise HTTPException(422, "NOT_IN_CATCHMENT")
    statuses = {
        s: ns.lookup(city.cfg, body.rental_type, row, s) for s in ns.sources(body.city, body.rental_type)
    }
    include_quotes(city.cfg, body.rental_type, [row])
    return dict(row=row, statuses=statuses)
