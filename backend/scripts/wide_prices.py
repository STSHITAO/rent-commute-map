"""Spatial, product-specific asking rent estimates. Evaluation always precedes full refitting."""

import argparse
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing

from backend.app.db.release_files import atomic_json
from backend.collection.estimation import Market, cell, evaluate, price_row
from backend.collection.paths import PLAN, rent_directory
from backend.collection.plans import plans
from backend.collection.storage import export


def build(folder):
    groups, edges = defaultdict(list), defaultdict(set)
    with closing(sqlite3.connect((folder / "research.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        places = {
            r["community_id"]: dict(r) for r in db.execute("SELECT * FROM communities ORDER BY community_id")
        }
        for r in db.execute(
            "SELECT * FROM representatives ORDER BY community_id,segment,source_id,source_listing_id"
        ):
            groups[r["community_id"], r["segment"]].append(dict(r))
        for a, b in db.execute("SELECT left_id,right_id FROM pairs"):
            edges[a].add(b)
            edges[b].add(a)
    cells = {key: cell(places[key[0]], key[1], entries) for key, entries in groups.items()}
    report, trials = evaluate(groups, cells, edges)
    export(folder / "holdout.csv", trials)
    market = Market(cells.values())
    rows = [price_row(c, seg, c, market) for (cid, seg), c in cells.items()]
    segments = sorted({seg for _, seg in cells})
    other = [
        row
        for p in places.values()
        if not p["has_rent"]
        for seg in segments
        if (row := price_row(p, seg, None, market))
    ]
    export(folder / "combined-rents.csv", rows)
    export(folder / "area-rents.csv", other)
    report["cell_methods"] = Counter(r["method"] for r in rows + other)
    report["estimates_by_segment"] = Counter(r["segment"] for r in other)
    report["no_sample_communities"] = len({r["community_id"] for r in other})
    atomic_json(folder / "validation.json", report)
    print(folder, report["cell_methods"], report["no_sample_communities"], flush=True)


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--preview", action="store_true")
    preview = args.parse_args().preview
    for city in plans(PLAN):
        build(rent_directory() / city / ("preview" if preview else ""))


if __name__ == "__main__":
    main()
