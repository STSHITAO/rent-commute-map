"""Serialize structured aggregates. Only declared identifiers can become SQL column names."""

import csv
import json
import re


def encode(value):
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
        if isinstance(value, (list, dict))
        else value
    )


def put(db, name, rows, keys):
    # Only program-defined table/column names; values always bound as SQL parameters.
    keys = keys.split()
    if not all(re.fullmatch(r"[a-z][a-z0-9_]*", field) for field in [name, *keys]):
        raise ValueError("Invalid table or primary key")
    if not rows:
        db.execute(f"CREATE TABLE {name} ({','.join(keys)})")
        return
    columns = list(rows[0])
    if not all(re.fullmatch(r"[a-z][a-z0-9_]*", k) for k in columns):
        raise ValueError("Unknown column")

    def affinity(column):
        value = next((row[column] for row in rows if row[column] is not None), None)
        if isinstance(value, int):
            return "INTEGER"
        return "REAL" if isinstance(value, float) else "TEXT"

    declarations = ",".join(f'"{col}" {affinity(col)}' for col in columns)
    db.execute(f"CREATE TABLE {name} ({declarations},PRIMARY KEY({','.join(keys)})) WITHOUT ROWID")
    marks = ",".join("?" for _ in columns)
    db.executemany(f"INSERT INTO {name} VALUES({marks})", ([encode(r[k]) for k in columns] for r in rows))


def export(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        if not rows:
            return
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows([{k: encode(v) for k, v in r.items()} for r in rows])
