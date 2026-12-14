"""Offline, registered-source single-district pilot. No network access or complete batches."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError, field_validator

from backend.app.config.city_config import CityConfigRegistry, CityId, Layout, _UniqueLoader
from backend.app.config.source_registry import SourceId, SourceRegistry
from backend.app.db.raw_store import DEFAULT_RAW_DB, RawObservationStore, _Catalog
from backend.app.db.release_files import atomic_json
from backend.app.db.rent_contract import (
    CollectionBatch,
    Identifier,
    Name,
    SamplingWindow,
    StrictModel,
    local_day,
    parse_instant,
    timestamp,
)
from backend.app.services.geo import Coordinates, to_wgs84
from backend.collection.cards import Card, public_identifier
from backend.scripts.collect_rent_listings import _ListingParser

PILOT = DEFAULT_RAW_DB.parent / "wp4b" / "pilot"
KEY = "source_id,city,campaign_id,round_no,slice_id,page_no"
CAMPAIGN = "(source_id,city,campaign_id)=(?,?,?)"
DDL = f"""
CREATE TABLE IF NOT EXISTS plans (
    source_id TEXT, city TEXT, campaign_id TEXT, spec TEXT NOT NULL,
    PRIMARY KEY (source_id,city,campaign_id)
);
CREATE TABLE IF NOT EXISTS pages (
    source_id TEXT, city TEXT, campaign_id TEXT, round_no INTEGER, slice_id TEXT, page_no INTEGER,
    state TEXT NOT NULL CHECK(state IN ('pending','done','retry','paused_blocked','failed')),
    attempts INTEGER NOT NULL DEFAULT 0, digest TEXT, observed_at TEXT,
    evidence_id TEXT, declared_pages INTEGER, declared_count INTEGER, metrics TEXT, records TEXT, quarantine TEXT,
    PRIMARY KEY ({KEY})
);
CREATE TABLE IF NOT EXISTS attempts (
    source_id TEXT, city TEXT, campaign_id TEXT, round_no INTEGER, slice_id TEXT, page_no INTEGER,
    attempt INTEGER, state TEXT, reason TEXT, metrics TEXT, elapsed_ms REAL, imported_at TEXT, evidence_id TEXT,
    PRIMARY KEY ({KEY},attempt)
);
"""


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Pilot(SamplingWindow):
    city: CityId
    source_id: SourceId
    campaign_id: Identifier
    adapter: Literal["lianjia_html", "partner_rows"]
    slice_id: Identifier
    district: Name
    district_aliases: list[Name] = Field(default_factory=list)
    layouts: list[Layout] = Field(min_length=1)
    rental_type: Literal["entire"]
    price_type: Literal["listing"]

    @property
    def key(self):
        return self.source_id, self.city, self.campaign_id

    def authorize(self, cities, sources, now):
        city = cities[self.city]
        if len(set(self.layouts)) != len(self.layouts) or not set(self.layouts) <= set(
            city.validation_layouts
        ):
            raise ValueError("INVALID_PILOT_LAYOUTS")
        if self.adapter == "lianjia_html" and self.source_id != "lianjia":
            raise ValueError("WRONG_ADAPTER_SOURCE")
        sources.require_local(self.source_id, local_day(now, city))
        sources.require_local(self.source_id, self.window_from)


class Page(StrictModel):
    city: CityId
    source_id: SourceId
    campaign_id: Identifier
    round_no: int = Field(ge=1, le=2)
    slice_id: Identifier
    page_no: int = Field(ge=1)
    observed_at: datetime
    declared_pages: int | None = Field(default=None, ge=1)
    declared_count: int | None = Field(default=None, ge=0)
    evidence_id: Identifier
    http_status: int = Field(ge=100, le=599)
    rows: list | None = None
    html: str | None = None
    acquisition_ms: float | None = Field(default=None, ge=0)

    _parse_time = field_validator("observed_at", mode="before")(parse_instant)
    _evidence = field_validator("evidence_id")(public_identifier)


class _PilotParser(_ListingParser):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if (
            self.card
            and tag in {"p", "div"}
            and "content__list--item--title" in dict(attrs).get("class", "").split()
        ):
            self.stack[-1] = (tag, "title", [])

    def handle_data(self, data):
        if self.card and re.search(r"已下架|已出租|已租出|已失效|停止出租", data):
            self.card["inactive"] = True
        if self.card and any(part == "title" for _, part, _ in self.stack):
            self.card.setdefault("title", []).append(data)
        else:
            super().handle_data(data)


def _lianjia_row(card):
    links = card["links"]
    desc = "".join(card["layout"])
    title = "".join(card.get("title", ())).strip()
    rooms = re.search(r"(?<!\d)([1-9]\d*)\s*[室房]", desc)
    price = re.fullmatch(r"\s*(\d+|\d{1,3}(?:,\d{3})+)\s*元\s*/?\s*月\s*", "".join(card["rent"]))
    area = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:㎡|平方米|m²)", desc)
    kinds = [
        value
        for label, value in (
            ("整租", "entire"),
            ("合租", "shared"),
            ("服务式公寓", "serviced_apartment"),
            ("集中式公寓", "serviced_apartment"),
        )
        if label in title + desc
    ]
    return dict(
        source_listing_id=card["id"],
        district=links[0] if links else None,
        community_name=links[2] if len(links) >= 3 else None,
        layout=rooms[1] + "br" if rooms else None,
        monthly_rent=int(price[1].replace(",", "")) if price else None,
        area_sqm=float(area[1]) if area else None,
        rental_type=kinds[0] if len(kinds) == 1 else None,
        price_type="listing",
        listing_status="inactive" if card.get("inactive") else "active",
    )


def parse_page(plan, page):
    """Classify every card once. Keep only validated fields, never the source response."""
    counts = Counter(
        cards=0, structure_errors=0, field_errors=0, filtered=0, anomalies=0, duplicates=0, valid=0
    )
    records, quarantine, seen, conflicts = [], [], {}, set()

    def result(reason=None):
        return reason, dict(counts), records, quarantine

    if page.http_status != 200:
        return result(f"HTTP_{page.http_status}")
    if plan.adapter == "lianjia_html":
        parser = _PilotParser()
        try:
            parser.feed(page.html or "")
            parser.close()
        except (ValueError, AttributeError, AssertionError):
            counts["structure_errors"] += 1
            return result("BAD_STRUCTURE")
        if parser.challenge or re.search(
            r"<title[^>]*>[^<]*(验证码|登录|访问限制|安全验证|访问异常|captcha)", page.html or "", re.I
        ):
            return result("ACCESS_RESTRICTED")
        if page.rows is not None or parser.card or bool(parser.cards) == parser.known_empty:
            counts["structure_errors"] += 1
            return result("BAD_STRUCTURE")
        cards = [_lianjia_row(row) for row in parser.cards]
    elif page.rows is not None and page.html is None:
        cards = page.rows
    else:
        counts["structure_errors"] += 1
        return result("BAD_STRUCTURE")
    counts["cards"] = len(cards)
    for item in cards:
        try:
            card = Card.model_validate(item)
        except ValidationError:
            counts["field_errors"] += 1
            continue
        if card.listing_status == "active" and (card.monthly_rent is None or card.area_sqm is None):
            counts["field_errors"] += 1
            continue
        if len({value is None for value in (card.lat, card.lng, card.coord_type)}) > 1:
            counts["field_errors"] += 1
            continue
        if (
            card.district not in [plan.district, *plan.district_aliases]
            or card.layout not in plan.layouts
            or card.rental_type != plan.rental_type
            or card.price_type != plan.price_type
        ):
            counts["filtered"] += 1
            continue
        row = {
            **card.model_dump(exclude_none=True),
            "district": plan.district,
            "source_id": plan.source_id,
            "city": plan.city,
            "observed_at": timestamp(page.observed_at),
        }
        prior = seen.get(card.source_listing_id)
        if prior == row:
            counts["duplicates"] += 1
            continue
        if prior is not None:
            conflicts.add(card.source_listing_id)
        seen[card.source_listing_id] = row
        # Diagnostic ranges only. Review extremes locally without clipping or inventing prices.
        if prior or (
            card.listing_status == "active"
            and (
                not 500 <= card.monthly_rent <= 50000
                or not 8 <= card.area_sqm <= 500
                or not 5 <= card.monthly_rent / card.area_sqm <= 500
            )
        ):
            counts["anomalies"] += 1
            quarantine.append(row)
            continue
        records.append(row)
        counts["valid"] += 1
    if conflicts:
        retained = []
        for row in records:
            if row["source_listing_id"] in conflicts:
                counts["valid"] -= 1
                counts["anomalies"] += 1
                quarantine.append(row)
            else:
                retained.append(row)
        records = retained
    if cards and counts["field_errors"] == len(cards):
        return result("ALL_FIELDS_FAILED")
    if (
        page.declared_pages is None
        or page.page_no > page.declared_pages
        or (not cards and page.declared_count != 0)
    ):
        return result("UNVERIFIED_PAGINATION")
    return result()


def _open(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(DDL)
    return db


def _freeze(db, plan):
    spec = _json(plan.model_dump(mode="json"))
    db.execute("INSERT OR IGNORE INTO plans VALUES(?,?,?,?)", (*plan.key, spec))
    if db.execute("SELECT spec FROM plans WHERE " + CAMPAIGN, plan.key).fetchone()[0] != spec:
        raise ValueError("CAMPAIGN_CHANGED")


def ingest(path, plan, page, cities, sources, *, now, resume=False):
    started = time.perf_counter()
    plan.authorize(cities, sources, now)
    if (page.source_id, page.city, page.campaign_id, page.slice_id) != (*plan.key, plan.slice_id):
        raise ValueError("WRONG_SLICE")
    day = local_day(page.observed_at, cities[plan.city])
    if page.observed_at > now or day != (plan.window_from if page.round_no == 1 else plan.window_to):
        raise ValueError("WRONG_OBSERVATION_DATE")
    key = (*plan.key, page.round_no, plan.slice_id, page.page_no)
    where = f"({KEY})=(?,?,?,?,?,?)"
    digest = hashlib.sha256(_json(page.model_dump(mode="json")).encode()).hexdigest()
    with closing(_open(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _freeze(db, plan)
        db.execute(f"INSERT OR IGNORE INTO pages ({KEY},state) VALUES(?,?,?,?,?,?,'pending')", key)
        prior = db.execute("SELECT * FROM pages WHERE " + where, key).fetchone()
        if prior["state"] == "done":
            if prior["digest"] != digest:
                raise ValueError("PAGE_ALREADY_COMMITTED")
            return {"state": "done", "replayed": True}
        if day != local_day(now, cities[plan.city]):
            raise ValueError("NO_BACKDATING")
        if prior["state"] == "failed" or (prior["state"] != "pending" and not resume):
            raise ValueError("PAGE_STOPPED")
        stopped = db.execute(
            "SELECT round_no,page_no FROM pages WHERE "
            + CAMPAIGN
            + " AND state IN ('paused_blocked','retry','failed')",
            plan.key,
        )
        if any(tuple(item) != (page.round_no, page.page_no) for item in stopped):
            raise ValueError("REVIEW_STOPPED_PAGE_FIRST")
        if page.round_no == 2:
            received, expected = db.execute(
                "SELECT count(*),max(declared_pages) FROM pages WHERE "
                + CAMPAIGN
                + " AND round_no=1 AND state='done'",
                plan.key,
            ).fetchone()
            if received != expected:
                raise ValueError("FIRST_ROUND_INCOMPLETE")
        total = db.execute(
            "SELECT count(*),max(declared_pages),max(declared_count) FROM pages WHERE "
            + CAMPAIGN
            + " AND round_no=? AND state='done'",
            key[:4],
        ).fetchone()
        if page.page_no != total[0] + 1:
            raise ValueError("PAGE_OUT_OF_SEQUENCE")
        reason, metrics, records, quarantine = parse_page(plan, page)
        if not reason and total[0] and (page.declared_pages, page.declared_count) != (total[1], total[2]):
            reason = "DECLARATION_CHANGED"
        attempt = prior["attempts"] + 1
        state = "done"
        if reason:
            state = "retry" if reason in {"HTTP_500", "HTTP_502", "HTTP_504"} else "paused_blocked"
            if attempt >= 3:
                state = "failed"
            records, quarantine = [], []
        metrics["acquisition_ms"] = page.acquisition_ms
        db.execute(
            f"""UPDATE pages SET state=?, attempts=?, digest=?, observed_at=?, evidence_id=?,
                   declared_pages=?, declared_count=?, metrics=?, records=?, quarantine=? WHERE {where}""",
            (
                state,
                attempt,
                digest,
                timestamp(page.observed_at),
                page.evidence_id,
                page.declared_pages,
                page.declared_count,
                _json(metrics),
                _json(records),
                _json(quarantine),
                *key,
            ),
        )
        db.execute(
            "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                *key,
                attempt,
                state,
                reason,
                _json(metrics),
                1000 * (time.perf_counter() - started),
                timestamp(now),
                page.evidence_id,
            ),
        )
        if state == "done" and page.page_no < page.declared_pages:
            db.execute(
                f"INSERT INTO pages ({KEY},state) VALUES(?,?,?,?,?,?,'pending')",
                (*key[:-1], page.page_no + 1),
            )
    return {"state": state, "reason": reason, "metrics": metrics, "replayed": False}


def _pages(path, plan):
    if not path.is_file():
        return [], []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        saved = db.execute("SELECT spec FROM plans WHERE " + CAMPAIGN, plan.key).fetchone()
        if saved and saved[0] != _json(plan.model_dump(mode="json")):
            raise ValueError("CAMPAIGN_CHANGED")
        return [
            list(db.execute(f"SELECT * FROM {table} WHERE {CAMPAIGN} ORDER BY round_no,page_no", plan.key))
            for table in ("pages", "attempts")
        ]


def report(path, plan):
    pages, attempts = _pages(path, plan)
    summaries, identities = [], []
    for number in (1, 2):
        done = [p for p in pages if p["round_no"] == number and p["state"] == "done"]
        metrics = Counter()
        ids = set()
        for page in done:
            metrics.update({k: v for k, v in json.loads(page["metrics"]).items() if k != "acquisition_ms"})
            ids.update(row["source_listing_id"] for row in json.loads(page["records"]))
        identities.append(ids)
        declared = done[0]["declared_count"] if done else None
        total = done[0]["declared_pages"] if done else None
        gaps = []
        if len(done) != total:
            gaps.append("MISSING_PAGES")
        if metrics["cards"] != declared:
            gaps.append("COUNT_UNVERIFIED")
        if metrics["field_errors"] or metrics["anomalies"]:
            gaps.append("REVIEW_REQUIRED")
        if metrics["duplicates"] or metrics["valid"] != len(ids):
            gaps.append("DUPLICATE_COVERAGE")
        summaries.append(
            dict(
                round_no=number,
                done=len(done),
                declared_pages=total,
                declared_count=declared,
                next_page=None if len(done) == total else len(done) + 1,
                metrics=dict(metrics),
                unique=len(ids),
                cross_page_duplicates=metrics["valid"] - len(ids),
                gaps=gaps,
                reconciled=not gaps,
            )
        )
    first, second = identities
    presence = {
        key: ("seen" if key in second else "not_seen" if summaries[1]["reconciled"] else "undetermined")
        for key in sorted(first | second)
    }
    return dict(
        plan=plan.model_dump(mode="json"),
        rounds=summaries,
        overlap=len(first & second),
        new_in_second=len(second - first),
        unique=len(first | second),
        latest_presence_status=presence,
        attempts=[{**dict(row), "metrics": json.loads(row["metrics"])} for row in attempts],
        production_eligible=False,
    )


def diagnose(path, plan, store, *, now):
    """Re-evaluate both cohorts against the same reviewed catalog, including sparse sites."""
    plan.authorize(store.cities, store.sources, now)
    city = store.cities[plan.city]
    latest = {}
    result = {}
    with store.read() as db:
        catalog = _Catalog(db, plan.city, city.rent_collection.catalog_match_max_m)
        pages, _ = _pages(path, plan)
        for number, period in ((1, "first"), (2, "combined")):
            for page in pages:
                if page["round_no"] != number or page["state"] != "done":
                    continue
                for row in json.loads(page["records"]):
                    key = row["source_listing_id"]
                    rank = (
                        row["observed_at"],
                        {"active": 0, "unknown": 1, "inactive": 2}[row["listing_status"]],
                    )
                    if key not in latest or rank > latest[key][0]:
                        latest[key] = rank, row
            result[period] = {}
            for layout in plan.layouts:
                levels = Counter(L1=0, L2=0, L3=0, L4=0)
                unmatched, matched = Counter(), Counter()
                for _, row in latest.values():
                    if row["listing_status"] != "active" or row["layout"] != layout:
                        continue
                    point = (
                        to_wgs84(Coordinates(lat=row["lat"], lng=row["lng"]), row["coord_type"])
                        if "lat" in row
                        else None
                    )
                    level, ids = (
                        catalog.classify(row, point)
                        if point is None or city.contains_point(point)
                        else ("L4", ())
                    )
                    levels[level] += 1
                    if level in {"L1", "L2"}:
                        matched[ids[0]] += 1
                    else:
                        unmatched[row["community_name"]] += 1
                count = sum(levels.values())
                result[period][layout] = dict(
                    active=count,
                    levels=dict(levels),
                    matched=sum(matched.values()),
                    coordinate_rate=sum(matched.values()) / count if count else None,
                    unmatched_names=dict(unmatched.most_common()),
                    distinct_matched=len(matched),
                    at_least_six=sum(n >= 6 for n in matched.values()),
                )
    result["delta_at_least_six"] = (
        {
            layout: result["combined"][layout]["at_least_six"] - result["first"][layout]["at_least_six"]
            for layout in plan.layouts
        }
        if all(item["reconciled"] for item in report(path, plan)["rounds"])
        else None
    )
    return result


def bridge(path, plan, store, *, now):
    """Each committed page is one reproducible, permanently partial WP1 input."""
    plan.authorize(store.cities, store.sources, now)
    results = []
    scopes = [
        dict(district=plan.district, layout=layout, rental_type=plan.rental_type, price_type=plan.price_type)
        for layout in plan.layouts
    ]
    for page in _pages(path, plan)[0]:
        if page["state"] != "done":
            continue
        content = "".join(_json(item) + "\n" for item in json.loads(page["records"])).encode()
        if not content:
            continue
        identity = [page[col] for col in KEY.split(",")]
        batch = CollectionBatch.model_validate(
            dict(
                batch_id="pilot-" + hashlib.sha256(_json(identity).encode()).hexdigest(),
                source_id=plan.source_id,
                city=plan.city,
                window_from=plan.window_from,
                window_to=plan.window_to,
                started_at=page["observed_at"],
                finished_at=page["observed_at"],
                status="partial",
                input_sha256=hashlib.sha256(content).hexdigest(),
                declared_scopes=scopes,
            )
        )
        results.append(
            store.import_pilot_batch(batch, content, lambda data: map(json.loads, data.splitlines()), now=now)
        )
    return results


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--plan", type=Path, required=True)
    commands = cli.add_subparsers(dest="mode", required=True)
    for mode in ("check", "bridge", "report"):
        commands.add_parser(mode)
    incoming = commands.add_parser("ingest")
    incoming.add_argument("--input", default="-", help="Local pilot JSON page or - for stdin")
    incoming.add_argument(
        "--resume", action="store_true", help="Only for a reviewed, re-authorized replacement page"
    )
    args = cli.parse_args()
    try:
        plan = Pilot.model_validate(
            yaml.load(args.plan.read_text(encoding="utf-8-sig"), Loader=_UniqueLoader)
        )
        cities, sources = CityConfigRegistry.load(), SourceRegistry.load()
        now = datetime.now(timezone.utc)
        plan.authorize(cities, sources, now)
        path = PILOT / "pages.sqlite3"
        if args.mode == "check":
            output = {"local_observation": True, "production_eligible": False}
        elif args.mode == "ingest":
            if args.input == "-":
                data = sys.stdin.buffer.read()
            else:
                file = Path(args.input).resolve()
                if plan.adapter != "partner_rows" or not file.is_relative_to((PILOT / "inbox").resolve()):
                    raise ValueError("ONLY_PARTNER_ROWS_UNDER_LOCAL_INBOX")
                data = file.read_bytes()
            output = ingest(
                path,
                plan,
                Page.model_validate(json.loads(data)),
                cities,
                sources,
                now=datetime.now(timezone.utc),
                resume=args.resume,
            )
        elif args.mode == "report":
            result = report(path, plan)
            if not result["attempts"]:
                raise ValueError("PILOT_NOT_STARTED")
            atomic_json(PILOT / f"{plan.campaign_id}.json", result)
            output = {
                key: value
                for key, value in result.items()
                if key not in {"attempts", "latest_presence_status"}
            }
        else:
            if not _pages(path, plan)[0]:
                raise ValueError("PILOT_NOT_STARTED")
            store = RawObservationStore(DEFAULT_RAW_DB, cities, sources)
            diagnostics = diagnose(path, plan, store, now=now)
            atomic_json(PILOT / f"{plan.campaign_id}.matches.json", diagnostics)
            output = {"batches": bridge(path, plan, store, now=now)}
    except (ValidationError, yaml.YAMLError, json.JSONDecodeError, UnicodeError, TypeError, KeyError):
        cli.error("Invalid pilot configuration, page envelope or registry")
    except (OSError, ValueError, sqlite3.Error) as exc:
        cli.error(str(exc) if re.fullmatch("[A-Z_]+", str(exc)) else "Pilot operation rejected")
    print(json.dumps(output, ensure_ascii=False))
    return int(output.get("state", "done") != "done")


if __name__ == "__main__":
    raise SystemExit(main())
