"""Canonical fields and district-scoped housing classification."""

from backend.collection.client import classify
from backend.collection.resolution import key, resolve_city

FIELDS = "city district source_id source_listing_id family issuer observed_at community_name layout area_sqm monthly_rent rental_type listing_status price_type product review".split()


def match(history, plan, limit):
    geo = resolve_city(history, plan, limit)
    for r in history:
        r["source_district"] = r["district"]
        r.update(geo["mapping"][key(r)])
        options = plan.get("district_options", {}).get(r["district"], {})
        if r["product"] in {"housing_candidate", "residential"}:
            r["product"] = classify(r["name"], r["product"])
            if any(k in options.get("mixed_use", []) for k in (r["name"], r["community_name"])):
                r["product"] = "mixed_use"
            if r["community_name"] in options.get("district_review", []):
                r["product"] = "district_review"
            if r["community_name"] in options.get("product_review", []):
                r["product"] = "product_review"
        if r["rental_type"] != "entire":
            reason = r["rental_type"]
        elif r["product"] not in {"housing_candidate", "residential"}:
            reason = r["product"]
        elif r["rule"] in {"ambiguous", "conflict", "unresolved_zone"}:
            reason = r["rule"]
        else:
            reason = "eligible"
        r["reason"] = reason
    return geo
