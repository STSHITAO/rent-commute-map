"""Replay local partial batches without promoting them to production."""

import json
from datetime import timedelta
from hashlib import sha256

from backend.app.db.rent_contract import CollectionBatch, SamplingWindow, parse_instant, quarter


def _sample_window(first, last):
    # WP1 requires a 7–14 day envelope, even for a partial one-day observation.
    end = max(last, first + timedelta(days=6))
    if quarter(first) != quarter(end):
        end = last
    return SamplingWindow(window_from=min(first, end - timedelta(days=6)), window_to=end)


def _persist(store, pages, window, catalog, assigned, *, city, district):
    store.import_catalog(city, [{k: v for k, v in x.items() if k != "city"} for x in catalog.values()])
    ids, replayed = [], 0
    for page in pages:
        source = page["source"]
        body = json.dumps(page["rows"], sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        key = sha256(f"{page['url']}|{page['observed_at']}".encode()).hexdigest()
        instant = parse_instant(page["observed_at"])
        batch = CollectionBatch(
            batch_id="local-list-" + key,
            source_id=source,
            city=city,
            **window.model_dump(),
            declared_scopes=[
                dict(district=district, layout=layout, rental_type=mode, price_type="listing")
                for layout, mode in sorted({(r["layout"], r["rental_type"]) for r in page["rows"]})
            ],
            started_at=instant,
            finished_at=instant,
            status="partial",
            input_sha256=sha256(body).hexdigest(),
        )
        replayed += store.import_pilot_batch(batch, body, json.loads)["replayed"]
        ids.append(batch.batch_id)
    # Catalog enrichment after a partial-page replay must not duplicate the original observation.
    with store.read() as db:
        pending = [
            (r["unmatched_id"], json.loads(r["normalized_payload_json"]).get("community_name"))
            for r in db.execute("SELECT * FROM unmatched_observations WHERE status='pending'")
        ]
    for key, name in pending:
        if name in assigned:
            store.resolve(key, assigned[name]["id"])
    return ids, replayed
