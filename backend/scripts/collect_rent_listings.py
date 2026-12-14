"""Import rental statistics or collect them slowly on a user-operated host."""

import argparse
import csv
import json
import os
import random
import re
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.db.rent_contract import local_day, parse_instant, timestamp
from backend.scripts.etl_rent_data import MONTH_PATTERN, ROOM_ALIASES, _key, read_records

OBSERVATION_FIELDS = (
    "city", "community_id", "community_name", "district", "subdistrict", "lat", "lng", "coord_type",
    "source_id", "source_listing_id", "observed_at", "layout", "rental_type", "price_type", "monthly_rent",
    "area_sqm", "listing_status", "data_tier",
)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def envelope(record: dict) -> dict:
    """Return six statistical fields. Keep coordinates and provenance grouped."""
    return {
        "city": record["city"],
        "community_name": record["community_name"],
        "location": {field: record.get(field) for field in ("district", "subdistrict", "lat", "lng", "coord_type")},
        "room_type": record.get("room_type") or None,
        "monthly_rent": record.get("monthly_rent") or None,
        "provenance": {field: record.get(field) for field in ("source", "snapshot_month")},
    }


def _flat(record: dict) -> dict:
    if "location" not in record:
        return record
    return {**record, **record["location"], **record["provenance"]}


def _catalog_key(city, district, community):
    return city, _key(district or ""), _key(community)


def load_catalog(path: Path) -> dict:
    catalog = {}
    for raw in read_records([path]):
        row = _flat(raw)
        if (
            not isinstance(row.get("city"), str) or not row.get("community_name")
            or row.get("lat") in (None, "") or row.get("lng") in (None, "")
            or row.get("coord_type") not in ("wgs84", "gcj02", "bd09")
        ):
            raise ValueError("Catalog rows require city, community_name, lat, lng and coord_type.")
        key = _catalog_key(row["city"], row.get("district"), row["community_name"])
        location = {field: row.get(field) or "" for field in ("district", "subdistrict")}
        location.update(
            lat=float(row["lat"]), lng=float(row["lng"]), coord_type=row["coord_type"],
        )
        if row.get("community_id"):
            location["community_id"] = row["community_id"]
        catalog[key] = location if key not in catalog or catalog[key] == location else None
    return catalog


class CollectionPaused(RuntimeError):
    def __init__(self, reason: str, retry_after: float = 0):
        super().__init__(reason)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Listing:
    district: str
    subdistrict: str
    community_name: str
    room_type: str
    monthly_rent: int
    source_listing_id: str | None
    rental_type: str | None
    area_sqm: float | None


class _ListingParser(HTMLParser):
    """Read only Link, price, and room-layout fields from rental result cards."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.card = None
        self.cards = []
        self.challenge = False
        self.known_empty = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if (
            classes & {"captcha", "geetest_panel", "verify-container", "security-verification"}
            or attrs.get("id", "").lower() in {"captcha", "geetest", "verifycode"}
        ):
            self.challenge = True
        if classes & {"content__empty", "content__list--empty", "noresult"}:
            self.known_empty = True
        if tag in VOID_TAGS:
            return
        part = None
        if "content__list--item" in classes and self.card is None:
            self.card = {"id": attrs.get("data-house_code") or attrs.get("data-code"), "links": [], "rent": [], "layout": []}
            part = "card"
        elif self.card is not None and "content__list--item--des" in classes:
            part = "description"
        elif self.card is not None and "content__list--item-price" in classes:
            part = "price"
        elif tag == "a" and any(part == "description" for _, part, _ in self.stack):
            part = "link"
        self.stack.append((tag, part, []))

    def handle_data(self, data):
        for _, part, chunks in reversed(self.stack):
            if part in {"price", "link"}:
                chunks.append(data)
                return
            if part == "description":
                self.card["layout"].append(data)
                return

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] != tag:
                continue
            for _, part, chunks in reversed(self.stack[index:]):
                if part == "price":
                    self.card["rent"].append("".join(chunks).strip())
                elif part == "link":
                    self.card["links"].append("".join(chunks).strip())
                elif part == "card":
                    self.cards.append(self.card)
                    self.card = None
            del self.stack[index:]
            break


def parse_lianjia_html(html: str) -> tuple[list[Listing], bool]:
    parser = _ListingParser()
    parser.feed(html)
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if parser.challenge or (title and re.search(r"验证码|安全验证|访问限制|访问异常|captcha", title[1], re.I)):
        raise CollectionPaused("Verification page received. Resume manually after review.")
    listings = []
    seen = set()
    for card in parser.cards:
        links = [link for link in card["links"] if link]
        rooms = re.search(r"(?<!\d)([123])\s*[室房]", "".join(card["layout"]))
        price = re.fullmatch(r"\s*(\d[\d,]*)\s*(?:元\s*/?\s*月?)?\s*", "".join(card["rent"]))
        if len(links) < 3 or not rooms or not price:
            continue
        house_code = card["id"]
        if house_code and house_code in seen:
            continue
        if house_code:
            seen.add(house_code)
        description = "".join(card["layout"])
        area = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:㎡|平方米|m²)", description)
        kinds = [kind for marker, kind in (("整租", "entire"), ("合租", "shared"), ("服务式公寓", "serviced_apartment"))
                 if marker in description]
        listings.append(Listing(
            *links[:3], f"{rooms[1]}br", int(price[1].replace(",", "")), house_code,
            kinds[0] if len(kinds) == 1 else None, float(area[1]) if area else None,
        ))
    if not parser.cards and not parser.known_empty:
        raise CollectionPaused("Unrecognized rental page. Review the response before resuming.")
    return listings, parser.known_empty and not parser.cards


def _retry_delay(value: str | None) -> float:
    try:
        if value and value.isdigit():
            return max(60, int(value))
        if value:
            return max(60, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        pass
    return 60


class BaseRentCollector(ABC):
    def __init__(self, city: str, district: str, month: str, *, delay: tuple[float, float] = (3, 6)):
        self.scope = {"city": city, "district": district, "snapshot_month": month}
        if not 0 <= delay[0] <= delay[1]:
            raise ValueError("Invalid delay range")
        self.delay = delay

    @abstractmethod
    def collect_page(self, page: int) -> tuple[list[dict], bool]:
        """Return statistical records and whether this is the end of the district."""

    def run(self, output: Path, max_pages: int, *, resume: bool = False) -> dict:
        """Commit each page and keep the last committed byte offset for recovery."""
        output.parent.mkdir(parents=True, exist_ok=True)
        with _collection_lock(output.with_suffix(output.suffix + ".lock")):
            return self._run_locked(output, max_pages, resume=resume)

    def _run_locked(self, output: Path, max_pages: int, *, resume: bool) -> dict:
        progress = output.with_suffix(output.suffix + ".progress.json")
        if progress.is_file():
            state = json.loads(progress.read_text(encoding="utf-8"))
            if state["scope"] != self.scope:
                raise ValueError("Use a separate output path for each city, district and month.")
        else:
            if output.exists() and output.stat().st_size:
                raise ValueError("This output already contains data without a collector checkpoint.")
            state = {"scope": self.scope, "next_page": 1, "byte_offset": 0, "completed": False}
            _checkpoint(progress, state)
        if state.get("paused") and (not resume or time.time() < state.get("retry_at", 0)):
            return state
        if state["completed"]:
            return state

        mode = "r+b" if output.exists() else "w+b"
        with output.open(mode) as sink:
            sink.seek(0, os.SEEK_END)
            if sink.tell() < state["byte_offset"]:
                raise ValueError("Output is shorter than its committed collection checkpoint.")
            sink.truncate(state["byte_offset"])
            sink.seek(state["byte_offset"])
            for page in range(state["next_page"], state["next_page"] + max_pages):
                time.sleep(random.uniform(*self.delay))
                try:
                    records, end = self.collect_page(page)
                except (CollectionPaused, httpx.RequestError) as error:
                    state["paused"] = str(error)
                    state["retry_at"] = time.time() + getattr(error, "retry_after", 0)
                    _checkpoint(progress, state)
                    return state
                for record in records:
                    sink.write((json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode())
                sink.flush()
                os.fsync(sink.fileno())
                state.update(next_page=page + 1, byte_offset=sink.tell(), completed=end)
                state.pop("paused", None)
                state.pop("retry_at", None)
                _checkpoint(progress, state)
                if end:
                    break
        return state


@contextmanager
def _collection_lock(path: Path):
    # The OS releases this advisory lock after process exit, including crashes.
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(f"Another collector is using {path}.") from error
        yield


def _checkpoint(path: Path, state: dict) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        target = Path(output.name)
        json.dump(state, output, ensure_ascii=False)
    try:
        target.replace(path)
    finally:
        target.unlink(missing_ok=True)


class LianjiaCollector(BaseRentCollector):
    def __init__(self, city, district, month, catalog, client, *, delay=(3, 6), configs=None, clock=None):
        super().__init__(city, district, month, delay=delay)
        configs = configs if configs is not None else CityConfigRegistry.load()
        config = configs.get(city)
        if config is None or not config.rent_collection.listing_host or not re.fullmatch(r"[a-z0-9]+", district):
            raise ValueError("Invalid city, unconfigured listing host, or invalid district URL slug")
        self.catalog = catalog
        self.client = client
        self.host = config.rent_collection.listing_host
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.unmatched = 0

    def collect_page(self, page: int) -> tuple[list[dict], bool]:
        city, district = self.scope["city"], self.scope["district"]
        response = self.client.get(f"https://{self.host}/zufang/{district}/pg{page}/")
        if response.status_code in (403, 429, 503):
            raise CollectionPaused(
                f"Collection paused after HTTP {response.status_code}.",
                _retry_delay(response.headers.get("Retry-After")),
            )
        if response.is_redirect:
            redirect = urlsplit(response.headers.get("Location", "")).path.lower()
            reason = "Verification redirect received." if re.search("verify|captcha", redirect) else "Website redirected the rental page."
            raise CollectionPaused(reason)
        if not response.is_success:
            raise CollectionPaused(f"Collection paused after HTTP {response.status_code}.")
        observed_at = timestamp(self.clock())
        listings, end = parse_lianjia_html(response.text)
        if any(not listing.source_listing_id for listing in listings):
            raise CollectionPaused("A listing has no stable source ID. Review the adapter before resuming.")
        records = []
        for listing in listings:
            place = self.catalog.get(_catalog_key(city, listing.district, listing.community_name))
            if place is None:
                self.unmatched += 1
            records.append({
                "city": city, "community_name": listing.community_name, "district": listing.district,
                "subdistrict": listing.subdistrict, **(place or {}),
                "layout": listing.room_type, "monthly_rent": listing.monthly_rent,
                "source_id": "lianjia", "source_listing_id": listing.source_listing_id,
                "observed_at": observed_at, "rental_type": listing.rental_type, "price_type": "listing",
                "area_sqm": listing.area_sqm, "listing_status": "active",
            })
        return records, end


def import_csv(source: Path, output: Path, mapping: dict, defaults: dict, catalog: dict) -> int:
    output.parent.mkdir(parents=True, exist_ok=True)
    with source.open(encoding="utf-8-sig", newline="") as incoming, output.open("x", encoding="utf-8") as sink:
        count = 0
        for row in csv.DictReader(incoming):
            record = {
                **defaults,
                **{field: row.get(column) for field, column in mapping.items() if row.get(column)},
            }
            record.setdefault("source", "open_dataset")
            if not record.get("city") or not (record.get("community_name") or record.get("community_id")):
                raise ValueError("CSV mappings or defaults must supply city and community_name.")
            key = _catalog_key(record["city"], record.get("district"), record.get("community_name", ""))
            if record.get("lat") in ("", None) or record.get("lng") in ("", None):
                record.update(catalog.get(key) or {})
            room = str(record.get("layout") or record.get("room_type") or "").strip()
            layout = ROOM_ALIASES.get(room, room.lower())
            if any(key in record for key in ("source_id", "source_listing_id", "observed_at")):
                if not record.get("source_id") or not record.get("source_listing_id"):
                    raise ValueError("WP1 CSV requires stable source and listing IDs")
                record.update(layout=layout, observed_at=timestamp(parse_instant(record.get("observed_at"))))
                sanitized = {key: record[key] for key in OBSERVATION_FIELDS if key in record}
            else:
                sanitized = envelope({**record, "room_type": layout})
            sink.write(json.dumps(sanitized, ensure_ascii=False) + "\n")
            count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    importer = commands.add_parser("import-csv", help="Map open CSV columns into statistical JSONL")
    importer.add_argument("source", type=Path)
    importer.add_argument("--field-map", type=Path, required=True, help="JSON mapping from standard field to CSV column")
    importer.add_argument("--defaults", type=Path, help="JSON defaults such as city, coord_type and snapshot_month")
    importer.add_argument("--catalog", type=Path, help="Optional local CSV or JSONL coordinate catalog")
    importer.add_argument("--output", type=Path, required=True)
    collector = commands.add_parser("lianjia", help="Host-only low-frequency collection with a local coordinate catalog")
    collector.add_argument("--city", required=True)
    collector.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    collector.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_REGISTRY)
    collector.add_argument("--district", required=True, help="District URL slug")
    collector.add_argument("--snapshot-month", required=True)
    collector.add_argument("--catalog", type=Path, required=True)
    collector.add_argument("--output", type=Path, required=True)
    collector.add_argument("--max-pages", type=int, default=5)
    collector.add_argument("--resume", action="store_true", help="Resume only after manually reviewing the pause reason")
    args = parser.parse_args()
    catalog = load_catalog(args.catalog) if args.catalog else {}
    if args.mode == "import-csv":
        mapping = json.loads(args.field_map.read_text(encoding="utf-8-sig"))
        defaults = json.loads(args.defaults.read_text(encoding="utf-8-sig")) if args.defaults else {}
        print(f"Imported {import_csv(args.source, args.output, mapping, defaults, catalog)} rows")
        return 0
    if args.max_pages < 1 or not re.fullmatch(MONTH_PATTERN, args.snapshot_month):
        parser.error("Expected a positive page limit and YYYY-MM snapshot month")
    try:
        configs = CityConfigRegistry.load(args.config_dir)
        config = configs[args.city]
        SourceRegistry.load(args.sources).require_local("lianjia", local_day(datetime.now(timezone.utc), config))
    except (OSError, ValueError, KeyError):
        parser.error("Live collection requires a configured city and registered local-use source")
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=15, headers={"User-Agent": "LocalRentStats/1.0"}) as client:
        adapter = LianjiaCollector(args.city, args.district, args.snapshot_month, catalog, client, configs=configs)
        state = adapter.run(args.output, args.max_pages, resume=args.resume)
    print(json.dumps({**state, "unmatched_catalog_rows": adapter.unmatched}, ensure_ascii=False))
    return 2 if state.get("paused") else 0


if __name__ == "__main__":
    raise SystemExit(main())
