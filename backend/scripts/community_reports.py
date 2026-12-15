"""Low frequency, district-level rent rankings. Separate reports, never create listings."""

import argparse
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
import yaml
from bs4 import BeautifulSoup

from backend.app.db.release_files import atomic_json
from backend.app.db.rent_contract import timestamp
from backend.collection.client import BASE
from backend.collection.entities import read
from backend.collection.validation.market import inspect_url, rank_rows, sections


def links(soup, source, url, areas, day):
    """Follow only explicitly linked district reports on this same registered host."""
    result = {}
    for link in soup.select("a[href]"):
        label = link.get_text(strip=True).removesuffix("租金")
        if label not in areas:
            continue
        target = urljoin(url, link["href"])
        try:
            inspect_url(source, target, day)
        except ValueError:
            continue
        result.setdefault(areas[label], target)
    return result


def pull(session, city, config, source, folder, max_pages):
    style, seed, url = config["reports"][source]
    districts = config["districts"]
    labels = {d: config.get("labels", {}).get(d, d.removesuffix("区")) for d in districts}
    targets = {seed: url}
    records = []
    path = folder / (source + ".json")
    previous = read(path) if path.exists() else []
    seen = {p["district"]: p for p in previous}
    last = 0
    for district in [seed] + [d for d in districts if d != seed]:
        if district not in targets or len(records) >= max_pages:
            continue
        address = targets[district]
        now = datetime.now(timezone.utc)
        family = inspect_url(source, address, now.date())
        label = labels[district]
        if district in seen:
            cached = seen[district]
            if cached["url"] != address or cached["city"] != city or cached["area"] != label:
                raise ValueError("Changed report plan")
            records.append(cached)
            targets.update(cached["links"])
            if cached["status"] != "ok":
                break
            continue
        time.sleep(max(0, last + 4 - time.monotonic()))
        info = dict(
            source_id=source,
            family=family,
            city=city,
            district=district,
            area=label,
            url=address,
            links={},
            rows=[],
            status="unavailable",
        )
        try:
            r = session.get(address, allow_redirects=False, timeout=(7, 20))
            if r.status_code != 200:
                raise ValueError(f"HTTP_{r.status_code}")
            soup = BeautifulSoup(r.content, "html.parser")
            if not soup.title or label not in soup.title.get_text() or "租" not in soup.title.get_text():
                raise ValueError("empty_or_verification")
            tokens = sections(soup, style, label)
            try:
                rows = rank_rows(tokens, label, tabs=5)
                tabs = 5
            except ValueError:
                rows = rank_rows(tokens, label)
                tabs = 2
            if not all(
                0 < v < 1_000_000
                and not re.search(r"电话|微信|联系|\d{7}|[0-9]+(?:单元|栋|幢|号楼|室)$", name)
                for _, _, name, v in rows
            ):
                raise ValueError("invalid_rank")
            more = (
                links(soup, source, address, {v: k for k, v in labels.items()}, now.date())
                if district == seed
                else {}
            )
            info.update(status="ok", links=more, rows=rows, tabs=tabs)
            targets.update(more)
        except requests.RequestException as exc:
            info["status"] = type(exc).__name__
        except ValueError as exc:
            info["status"] = str(exc)[:60]
        last = time.monotonic()
        info["observed_at"] = timestamp(datetime.now(timezone.utc))
        records.append(info)
        seen[district] = info
        atomic_json(path, list(seen.values()))
        print(city, source, district, info["status"], len(info["rows"]), len(targets), flush=True)
        if info["status"] != "ok":
            break
    return records


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--plan", type=Path, default=Path("config/collection/community_reports.yaml"))
    p.add_argument("--city", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--limit", type=int, default=14)
    a = p.parse_args()
    if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", a.run) or a.limit < 1:
        p.error("invalid run or limit")
    cfg = yaml.safe_load(a.plan.read_text(encoding="utf-8-sig"))[a.city]
    folder = BASE / "community" / a.run / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    with requests.Session() as session:
        session.trust_env = False
        for source in cfg["reports"]:
            pull(session, a.city, cfg, source, folder, a.limit)


if __name__ == "__main__":
    main()
