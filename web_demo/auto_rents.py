"""Build a read-only price view for a local recommendation, without doing any network I/O."""

import json
from collections import Counter
from copy import copy
from dataclasses import replace
from datetime import date
from hashlib import sha256

from backend.app.demo_data import residential_directory
from backend.collection.target_quotes import include_quotes
from backend.collection.targeting import name_key, public_name


def _items(homes, prices):
    # The whole directory is needed to reject same-district namesakes and cross-scope duplicates.
    counts = Counter((h.district, name_key(h.name)) for h in homes.values())
    for cid, h in homes.items():
        if not public_name(h.name) or counts[h.district, name_key(h.name)] != 1:
            continue
        previous = prices.get(cid)
        yield dict(
            community_id=cid,
            name=h.name,
            district=h.district,
            searchable=True,
            baseline_n=previous.independent_sample_count if previous else 0,
            baseline_mean=previous.rent if previous else None,
        )


def priced_city(city, mode):
    """Always overlay the immutable base, never the result of a previous refresh."""
    view = copy(city)
    view.auto_quotes = {}
    if not hasattr(city, "mean_groups"):
        return view
    unit = ("any", mode, "listing")
    homes = residential_directory(city)
    prices = city.mean_groups.get(unit, {})
    rows = list(_items(homes, prices))
    include_quotes(city.cfg, mode, rows)
    view.auto_quotes = {r["community_id"]: r["lookup"] for r in rows if "lookup" in r}
    if not view.auto_quotes:
        return view
    # Pin lookup outcomes too. An explicit empty page is different from an unqueried community.
    digest = sha256(json.dumps([city.rent_version, mode, view.auto_quotes], sort_keys=True).encode())
    view.rent_version = "auto-" + digest.hexdigest()[:20]
    accepted = {cid: q for cid, q in view.auto_quotes.items() if q["usable"]}
    if not accepted:
        return view

    view.mean_groups = {**city.mean_groups, unit: dict(prices)}
    view.info = dict(city.info)
    coordinates = {
        cid: item["coordinate_source"]
        for (_, cid), item in city.info.items()
        if item.get("coordinate_source")
    }
    for cid, q in accepted.items():
        n = q["quoted_n"]
        view.mean_groups[unit][cid] = replace(
            prices.get(cid, homes[cid]),
            rent=q["quoted_mean"],
            rent_p25=q["p25"],
            rent_p75=q["p75"],
            independent_sample_count=n,
            observed_from=date.fromisoformat(q["observed_from"]),
            observed_to=date.fromisoformat(q["observed_to"]),
            confidence="reference" if n >= 6 else "low_sample",
        )
        view.info[unit, cid] = dict(
            segment="community_" + mode,
            method="community_mean",
            source_count=q["source_count"],
            source_families=q["source_families"],
            coordinate_source=coordinates.get(cid, "demo_directory"),
            rent_mean=q["quoted_mean"],
            observed_rent_median=q["median"],
            area_p25=q["area_p25"],
            area_median=q["area_median"],
            area_p75=q["area_p75"],
        )
    means = [h for group in view.mean_groups.values() for h in group.values()]
    view.mean_stats = dict(
        communities=len({h.id for h in means}),
        samples=sum(h.independent_sample_count for h in means),
        observed_to=max(h.observed_to for h in means),
    )
    # All quoted homes were already in city.points. Retire their no-sample references on this copy.
    view.area_groups = {
        k: {cid: h for cid, h in group.items() if cid not in accepted}
        for k, group in city.area_groups.items()
    }
    view.area_count = len({cid for group in view.area_groups.values() for cid in group})
    return view
