"""Resolve demo inputs against the checkout even when imported outside the project root."""

from pathlib import Path

from backend.app.db.raw_store import ROOT
from backend.collection.entities import read

PLAN = ROOT / "config/collection/citywide.yaml"
DEMO = ROOT / "config/city_demo.json"


def rent_directory(config: Path = DEMO) -> Path:
    """Research builds may write aggregates only below the ignored local data directory."""
    result = (ROOT / read(config)["rents_dir"]).resolve()
    if not result.is_relative_to((ROOT / "data/local/wp4b").resolve()):
        raise ValueError("Expected a local research rent directory")
    return result
