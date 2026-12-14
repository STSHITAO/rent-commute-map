"""Config-driven, resumable local list sampling. An adapter never fetches its own URLs."""

import json
import math
import re
import time
from collections import Counter
from datetime import datetime, timezone
from importlib import import_module
from typing import Literal
from urllib.parse import urlsplit

import requests
import yaml

from backend.app.config.city_config import CityConfigRegistry
from backend.app.config.source_registry import SourceRegistry
from backend.app.db.raw_store import ROOT, normalize_name
from backend.app.db.release_files import atomic_json
from backend.app.db.rent_contract import local_day, timestamp
from backend.collection.adapters.municipal import community_label, organization
from backend.collection.cards import Card

BASE = ROOT / "data/local/wp4b"
DEFAULT = ROOT / "config/collection/multi.yaml"


class ResearchCard(Card):
    rental_type: Literal["entire", "shared", "serviced_apartment", "unknown"]


def load_plan(path=DEFAULT):
    plan = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    city = CityConfigRegistry.load()[plan["city"]]
    plan["city_label"] = city.display_name
    return plan


def measure(value, unit):
    token = normalize_name(str(value)).replace("²", "2")
    if token in {"面议", "价格面议", "面谈"}:
        raise ValueError("negotiable")
    if token in {"none", "", "未知", "-"}:
        raise ValueError("missing_" + unit)
    match = re.fullmatch(r"(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(.*)", token)
    factors = (
        {
            "": 1,
            "元": 1,
            "元/月": 1,
            "元每月": 1,
            "万元/月": 10000,
            "万/月": 10000,
            "元/年": 1 / 12,
            "万元/年": 10000 / 12,
        }
        if unit == "rent"
        else {"": 1, "平": 1, "平方米": 1, "平米": 1, "m2": 1, "ft2": 0.09290304, "平方英尺": 0.09290304}
    )
    if not match or match[2] not in factors:
        raise ValueError("invalid_unit_" + unit)
    val = float(match[1].replace(",", "")) * factors[match[2]]
    if not math.isfinite(val) or val <= 0:
        raise ValueError("nonpositive_" + unit)
    return round(val, 3)


def classify(name, product):
    if product in {"office", "shop", "commercial_apartment", "serviced_apartment", "managed"}:
        return product
    if re.search("写字楼|办公楼|商务楼|办公房", name):
        return "office"
    if re.search("门面房|商铺|店铺", name):
        return "shop"
    if re.search("酒店式|商住|商务公寓|商业公寓|loft", name, re.I):
        return "commercial_apartment"
    if re.search("长租公寓|集中式公寓", name):
        return "serviced_apartment"
    if re.search("公寓|酒店|广场|中心|大厦|写字间|国际城|商贸|大楼|商业街", name):
        return "unknown"
    return product if product in {"residential", "housing_candidate"} else "unknown"


def clean(raw, plan, source, at, rooms=None):
    if not raw:
        raise ValueError("incomplete")
    city = plan["city"]
    if raw.get("city", city) not in {city, plan["city_label"], plan["city_label"] + "市"}:
        raise ValueError("outside_city")
    district = str(raw.get("district") or "").strip().removeprefix(plan["city_label"] + "市")
    target = plan["district"]
    if district not in (target, target.removesuffix("区")):
        raise ValueError("outside_district" if district else "missing_district")
    layout = normalize_name(str(raw.get("layout", ""))).translate(
        str.maketrans("一二三四五六七八九", "123456789")
    )
    m = re.fullmatch(r"(\d+)(?:br|居室?|室(?:\d厅)?|房(?:\d厅)?)", layout)
    if not m:
        raise ValueError("invalid_layout")
    # For a room let the reported layout describes the dwelling, never the priced unit.
    requested = plan["sources"][source].get("requested_mode")
    if int(m[1]) < 1 or (rooms and rooms != int(m[1])) or (not requested and int(m[1]) not in (1, 2)):
        raise ValueError("outside_layout")
    name = community_label(str(raw.get("community_name") or "").strip())
    if not name or not raw.get("source_listing_id"):
        raise ValueError("missing_identity")
    inactive = raw.get("listing_status") in {"inactive", "unknown"}
    if inactive and (not raw.get("area_sqm") or not raw.get("monthly_rent")):
        # An explicit withdrawal supersedes old quotes even without a current asking price.
        area = rent = None
    else:
        area = measure(raw.get("area_sqm"), "area")
        rent = measure(raw.get("monthly_rent"), "rent")
    if area and (area < 2 or area > 2000 or rent < 10 or rent > 1000000 or not 1 <= rent / area <= 3000):
        raise ValueError("implausible_scale")
    flags = []
    if area:
        for ok, flag in [
            (8 <= area <= 500, "area"),
            (500 <= rent <= 50000, "rent"),
            (5 <= rent / area <= 500, "unit_rent"),
        ]:
            if not ok:
                flags.append(flag)
    mode = raw.get("rental_type")
    mode = {"整租": "entire", "合租": "shared"}.get(mode, mode)
    if requested and requested != mode:
        raise ValueError("outside_mode")
    try:
        card = ResearchCard(
            source_listing_id=raw["source_listing_id"],
            community_name=name,
            district=target,
            rental_type=mode,
            layout=m[1] + "br",
            price_type="listing",
            area_sqm=area,
            monthly_rent=rent,
            listing_status=raw.get("listing_status"),
        )
    except ValueError:
        raise ValueError("invalid_card") from None
    spec = plan["sources"][source]
    product = classify(name, spec.get("product_override", raw.get("product", spec["product"])))
    return dict(
        **card.model_dump(exclude={"lat", "lng", "coord_type"}),
        city=city,
        source_id=source,
        observed_at=at,
        product=product,
        review=flags,
        issuer=organization(raw.get("issuer")) if spec.get("adapter") == "core:municipal" else None,
    )


def adapter(name):
    if not re.fullmatch(r"[a-z_]+:[a-z0-9_]+", name):
        raise ValueError("Invalid list adapter")
    module, func = name.split(":")
    return getattr(import_module("backend.collection.adapters." + module), "parse_" + func)


def public_form(spec, registry_url, district, rooms, page):
    """POST is limited to a registered list endpoint and the adapter's public search fields."""
    method = spec.get("method", "GET")
    if method == "GET":
        return None
    if method != "POST" or registry_url != spec["first"] or spec.get("next", registry_url) != registry_url:
        raise ValueError("Unexpected search endpoint")
    parser = adapter(spec["adapter"])
    module = import_module(parser.__module__)
    form = getattr(module, spec["adapter"].split(":")[1] + "_form")
    fields = form(district=district, rooms=rooms, page=page)
    if spec.get("project"):
        name = spec["project"]
        if "projectName" not in fields or not re.fullmatch(r"[\u4e00-\u9fff·（）()-]{2,32}", name):
            raise ValueError("Invalid public project search")
        fields["projectName"] = name
    return fields


def collect(plan, source, run, pages, start=1, *, session=None):
    from contextlib import nullcontext

    spec = plan["sources"][source]
    city = CityConfigRegistry.load()[plan["city"]]
    record = SourceRegistry.load().require_local(source, local_day(datetime.now(timezone.utc), city))
    parse = adapter(spec["adapter"])
    directory = BASE / "multi/pages" / run
    directory.mkdir(parents=True, exist_ok=True)
    seen = set()
    stop = set()
    last = 0
    success = True
    with requests.Session() if session is None else nullcontext(session) as session:
        session.trust_env = False
        for page in range(start, start + pages):
            if page > 1 and not spec.get("next"):
                break
            for rooms in spec.get("rooms", [1, 2]):
                if rooms in stop:
                    continue
                url = spec["first" if page == 1 else "next"].format(
                    rooms=rooms, page=page, code=spec.get("codes", {}).get(rooms)
                )
                if (
                    urlsplit(url).scheme != "https"
                    or urlsplit(url).netloc != urlsplit(record.acquisition_url).netloc
                ):
                    raise ValueError("Unexpected source host")
                form = public_form(spec, record.acquisition_url, plan["district"], rooms, page)
                path = directory / f"{source}-{rooms or 'all'}br-{page:03}.json"
                if path.exists():
                    prior = json.loads(path.read_bytes())
                    if prior["url"] != url or prior.get("search_form") != form:
                        raise ValueError("Changed page key")
                    seen.add(tuple(sorted(x["source_listing_id"] for x in prior["rows"])))
                    continue
                time.sleep(max(0, last + max(3, spec.get("interval_seconds", 3)) - time.monotonic()))
                t = time.monotonic()
                r = session.request(
                    "GET" if form is None else "POST", url, data=form, timeout=(8, 20), allow_redirects=False
                )
                at = timestamp(datetime.now(timezone.utc))
                if r.status_code == 404 and page > 1:
                    print(source, rooms, page, "HTTP_404", flush=True)
                    stop.add(rooms)
                    success = False
                    last = time.monotonic()
                    continue
                if r.status_code == 503 and not r.headers.get("Retry-After") and len(r.content) < 4096:
                    if not re.search(
                        r"登录|验证|captcha|challenge|blocked|forbidden|频繁|访问受限|访问限制", r.text, re.I
                    ):
                        raise ValueError("TEMPORARY_503")
                if r.status_code != 200:
                    raise ValueError(f"HTTP_{r.status_code}")
                cards = parse(
                    r.content.decode(spec.get("encoding", "utf-8-sig")),
                    city=plan["city"],
                    district=plan["district"],
                    rooms=rooms,
                    page=page,
                    **spec.get("params", {}),
                )
                if not cards:
                    raise ValueError("No listing cards")
                metrics, rows, rejected = Counter(cards=len(cards)), [], []
                for position, card in enumerate(cards, 1):
                    try:
                        rows.append(clean(card, plan, source, at, rooms))
                    except ValueError as exc:
                        metrics[str(exc)] += 1
                        rejected.append({"position": position, "reason": str(exc)})
                if spec.get("project") and any(spec["project"] not in r["community_name"] for r in rows):
                    raise ValueError("PROJECT_FILTER_MISMATCH")
                ids = tuple(sorted(x["source_listing_id"] for x in rows))
                if metrics["incomplete"] == len(cards):
                    raise ValueError("All cards failed structured extraction")
                if ids and ids in seen:
                    raise ValueError("Repeated listing page")
                seen.add(ids)
                metrics["accepted"] = len(rows)
                last = time.monotonic()
                atomic_json(
                    path,
                    dict(
                        source=source,
                        url=url,
                        observed_at=at,
                        search_form=form,
                        metrics=dict(metrics),
                        seconds=round(last - t, 3),
                        rows=rows,
                        rejected=rejected,
                    ),
                )
                print(path.name, round(last - t, 2), metrics, flush=True)
    return success
