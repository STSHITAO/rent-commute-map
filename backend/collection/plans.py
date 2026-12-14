"""Low-frequency public lists, disjoint room-let and entire-unit slices."""

from copy import deepcopy
from pathlib import Path

import yaml

from backend.collection.client import load_plan

DEFAULT = Path("config/collection/catchments.yaml")


def for_area(plan, source, district, rooms):
    spec = deepcopy(plan["sources"][source])
    code = plan["districts"][district][source]
    for key in ("first", "next"):
        if key in spec:
            spec[key] = spec[key].replace("{area}", str(code))
    if parameter := spec.pop("index_parameter", None):
        spec.setdefault("params", {})[parameter] = code
    spec["rooms"] = [rooms]
    return {**plan, "district": district, "sources": {source: spec}}


def plans(path=DEFAULT):
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if "parent" not in data:
        return data["cities"]
    base = plans(Path(data["parent"]))
    result = {}
    for city, overrides in data["cities"].items():
        selected = {k: base[city]["sources"][k] for k in overrides["targets"]}
        result[city] = dict(base[city], sources=selected, targets=overrides["targets"])
    return result


def target_jobs(base, scope, source):
    for i, target in enumerate(scope["targets"][source]):
        district = target["district"]
        if district not in scope["districts"]:
            raise ValueError("Unknown focus district")
        for rooms in target["rooms"]:
            mode = "shared" if rooms is None else "entire"
            spec = dict(
                base["sources"][source],
                **scope["sources"][source][mode],
                requested_mode=mode,
                rooms=[rooms],
                focus_label=target["label"],
            )
            if "index" in target:
                for key in ("first", "next"):
                    spec[key] = spec[key].replace("_d-{area}", "_d-{area}_d1-" + str(target["index"]))
                spec["params"] = dict(neighborhood=[target["index"], target["label"]])
            else:
                spec["project"] = target["label"]
            plan = dict(base, district=district, sources={source: spec})
            if district in plan.get("districts", {}):
                plan = for_area(plan, source, district, rooms)
            yield plan, f"{source}/target-{i}-{mode}", rooms, 1


def jobs(city, scope, source):
    base = load_plan(Path(scope["base"]))
    if base["city"] != city:
        raise ValueError("Invalid city scope")
    if "targets" in scope:
        yield from target_jobs(base, scope, source)
        return
    modes = scope["sources"][source]
    for offset in range(max(v["pages"] for v in modes.values())):
        for i, district in enumerate(scope["districts"]):
            for mode, override in modes.items():
                if offset >= override["pages"]:
                    continue
                for rooms in [None] if mode == "shared" or scope.get("all_layouts") else [1, 2]:
                    spec = dict(base["sources"][source], **override, requested_mode=mode, rooms=[rooms])
                    plan = dict(base, district=district, sources={source: spec})
                    if district in plan.get("districts", {}):
                        plan = for_area(plan, source, district, rooms)
                    yield plan, f"{source}/{i}-{mode}", rooms, override["start"] + offset
