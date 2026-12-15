"""Search the local place index by commute before inspecting any rent information."""

import re
import unicodedata
from collections import Counter
from math import inf

from backend.app.engine.interfaces import RoutingUnavailable


def name_key(name):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name))


def public_name(name):
    return bool(
        re.fullmatch(r"[\w·()（）\- ]{2,50}", name)
        and not re.search(r"\d{7}|\d+\s*(?:栋|幢|室|单元|号楼|号门)|电话|微信|联系", name)
    )


def reachable(city, body, works):
    """No layout, sample, price or budget prefilter. Fail closed on incomplete routes."""
    from backend.app.demo_data import residential_directory

    directory = residential_directory(city)
    duplicates = Counter((h.district, name_key(h.name)) for h in directory.values())
    limit = body.max_home_walk_minutes
    homes = [h for h in directory.values() if city.routing.access.walks(h.point, limit).min() <= limit]
    points = [h.point for h in homes]
    columns = []
    for point in works:
        routes = (
            city.routing.evaluate_many(
                points, point, max_home_walk_minutes=limit, max_commute_minutes=inf, safe_pruning=False
            )
            if points
            else []
        )
        if len(routes) != len(points) or any(r.status == "failed" for r in routes):
            raise RoutingUnavailable("Incomplete commute results")
        columns.append([float(r.route.minutes) if r.status == "ok" and r.route else inf for r in routes])
    caps = [w.max_commute_minutes for w in body.ordered_workplaces]
    means = city.mean_groups.get(("any", body.rental_type, "listing"), {})
    results = []
    for i, h in enumerate(homes):
        minutes = [column[i] for column in columns]
        if any(t > cap for t, cap in zip(minutes, caps, strict=True)):
            continue
        if body.max_total_commute_minutes is not None and sum(minutes) > body.max_total_commute_minutes:
            continue
        price = means.get(h.id)
        results.append(
            dict(
                community_id=h.id,
                name=h.name,
                district=h.district,
                minutes=minutes,
                searchable=public_name(h.name) and duplicates[h.district, name_key(h.name)] == 1,
                baseline_n=price.independent_sample_count if price else 0,
                baseline_mean=price.rent if price else None,
                baseline_day=str(price.observed_to) if price else None,
            )
        )
    results.sort(key=lambda r: (max(r["minutes"]), sum(r["minutes"]), r["community_id"]))
    return dict(
        directory=len(directory),
        walkable=len(homes),
        reachable=len(results),
        no_price=sum(r["baseline_n"] == 0 for r in results),
        thin=sum(0 < r["baseline_n"] < 3 for r in results),
        items=results,
    )


def targets(items):
    """Two gaps, one thin sample per cycle. Do not favor cheaper communities."""
    missing = [r for r in items if r["searchable"] and not r["baseline_n"]]
    thin = [r for r in items if r["searchable"] and 0 < r["baseline_n"] < 3]
    for i in range(max(len(thin), (len(missing) + 1) // 2)):
        yield from missing[2 * i : 2 * i + 2]
        yield from thin[i : i + 1]
