"""Measure pinned immutable releases through local ASGI with no network calls."""

import argparse
import ctypes
import json
import os
import platform
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from backend.app.config.city_config import DEFAULT_CONFIG_DIR, CityConfigRegistry
from backend.app.config.source_registry import DEFAULT_SOURCE_REGISTRY, SourceRegistry
from backend.app.main import ROOT, create_app
from backend.app.services.perf_report import ROUTE_COUNTS, WORKLOADS, matches_target, validate_report, verify_report_file
from backend.scripts.build_metro_graph import write_artifact
from backend.scripts.release_audit import open_release, protect_outputs


class PublicStaticCache:
    """Cache one public unparameterized response for this fixed-release process."""

    path = "/api/v1/cities"
    header = "x-wp4a-cache"

    def __init__(self, app):
        self.app = app
        self.response = None

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "GET" or scope["path"] != self.path
                or scope["query_string"] or {b"authorization", b"cookie", b"range"} & {key for key, _ in scope["headers"]}):
            await self.app(scope, receive, send)
            return
        if self.response is not None:
            start, chunks = self.response
            await send({**start, "headers": [*start["headers"], (self.header.encode(), b"HIT")]})
            for chunk in chunks:
                await send(dict(chunk))
            return
        messages = []

        async def capture(message):
            messages.append(dict(message))
            await send(message)

        await self.app(scope, receive, capture)
        if messages[0]["status"] == 200 and not any(
            key == b"set-cookie" or (key == b"cache-control" and (b"private" in value or b"no-store" in value))
            for key, value in messages[0]["headers"]
        ):
            self.response = messages[0], messages[1:]


def _windows_memory():
    from ctypes import wintypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (key, ctypes.c_uint64) for key in ("total", "available", "page", "available_page", "virtual", "available_virtual", "extended")
        ]

    class Counters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (key, ctypes.c_size_t) for key in ("peak", "current", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                                              "pagefile", "peak_pagefile")
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    memory, counters = MemoryStatus(), Counters()
    memory.length, counters.size = ctypes.sizeof(memory), ctypes.sizeof(counters)
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)) or not psapi.GetProcessMemoryInfo(
        kernel.GetCurrentProcess(), ctypes.byref(counters), counters.size,
    ):
        raise OSError(ctypes.get_last_error(), "Unable to read Windows memory counters")
    mask, system = ctypes.c_size_t(), ctypes.c_size_t()
    ok = kernel.GetProcessAffinityMask(kernel.GetCurrentProcess(), ctypes.byref(mask), ctypes.byref(system))
    return memory.total / 2**20, counters.peak / 2**20, mask.value.bit_count() if ok else (os.cpu_count() or 1)


def _system_resources():
    if os.name == "nt":
        return _windows_memory()
    import resource

    try:
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError):
        import subprocess

        memory = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()) / 2**20
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    if platform.system() == "Linux":
        # A 2C4G container can run on a larger host. Read the effective cgroup lane when available.
        cgroup = Path("/sys/fs/cgroup")
        try:
            for row in Path("/proc/self/cgroup").read_text().splitlines():
                if row.startswith("0::"):
                    nested = cgroup / row[3:].lstrip("/")
                    if nested.is_dir():
                        cgroup = nested
                    break
            limit = (cgroup / "memory.max").read_text().strip()
            if limit != "max":
                memory = min(memory, int(limit) / 2**20)
            quota, period = (cgroup / "cpu.max").read_text().split()
            if quota != "max":
                cpus = min(cpus, int(quota) / int(period))
        except (OSError, ValueError):
            pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return memory, peak / (2**20 if platform.system() == "Darwin" else 2**10), cpus


def _queries(city, layout, network, rents, count, seed, couple):
    stations = [station for station in network.stations if station.operating and city.contains_point(station.point)]
    if len(stations) < 2:
        raise ValueError("Performance queries need at least two operating stations in the service area")
    prng = random.Random(seed)
    price_points = np.quantile(rents, [.6, .85, 1]).tolist()
    result = []
    for index in range(count):
        chosen = prng.sample(stations, 2 if couple else 1)
        work = [
            {"workplace_id": key, "name": f"工作地 {key}", "lat": station.point.lat, "lng": station.point.lng,
             "coord_type": "wgs84", "max_commute_minutes": (30, 45, 60, 90)[(index + position) % 4],
             "time_value_yuan_per_hour": 40, "commuting_days_per_month": 22}
            for position, (key, station) in enumerate(zip(("A", "B"), chosen))
        ]
        result.append({
            "city": city.city_id, "layout": layout, "mode_type": "couple" if couple else "single",
            "commute_mode": "metro", "workplaces": work,
            "max_monthly_rent": price_points[index % len(price_points)],
            "max_home_walk_minutes": (10, 15, 20, 25)[(index // 3) % 4],
        })
    return result


def _measure(client, workload, concurrency, inputs, heatmap_path):
    def request(body):
        start = time.perf_counter_ns()
        if workload in {"single", "couple"}:
            response = client.post("/api/v1/optimize", json=body)
        else:
            response = client.get(PublicStaticCache.path if workload == "static_hit" else heatmap_path)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        status = f"HTTP_{response.status_code}"
        metadata = {}
        detail = None
        if workload in {"single", "couple"}:
            payload = response.json()
            metadata = payload.get("metadata") or {}
            detail = payload.get("reason_code")
            if response.is_success:
                status = payload["status"]
        return elapsed, status, detail, metadata, response.headers.get(PublicStaticCache.header) == "HIT"

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        measurements = list(pool.map(request, inputs))
    times, statuses, failures, routing = [], Counter(), Counter(), Counter()
    cache_hits = 0
    for elapsed, status, reason, metadata, hit in measurements:
        times.append(elapsed)
        statuses[status] += 1
        if status not in {"OK", "NO_FEASIBLE", "HTTP_200"}:
            failures[reason or status] += 1
        if workload in {"single", "couple"}:
            routing.update({key: metadata.get(key, 0) for key in ROUTE_COUNTS})
        cache_hits += hit
    p50, p95, p99 = map(float, np.percentile(times, [50, 95, 99]))
    return {
        "workload": workload, "concurrency": concurrency, "samples": len(times),
        "p50_ms": p50, "p95_ms": p95, "p99_ms": p99, "status_counts": dict(statuses),
        "failure_counts": dict(failures), "routing_counts": dict(routing), "cache_hits": cache_hits,
    }


def benchmark(audit, registry, city_id, layout, *, count=200, concurrencies=(1, 5), seed=42):
    if count < 1 or not concurrencies or min(concurrencies) < 1 or len(set(concurrencies)) != len(concurrencies):
        raise ValueError("Expected positive query count and distinct positive concurrency levels")
    city = registry[city_id]
    network = audit.snapshot.metro_network(city_id)
    release = audit.metadata(city, layout)
    units = [unit for unit in audit.snapshot.units if (unit.city, unit.layout, unit.rental_type, unit.price_type) ==
             (city_id, layout, "entire", "listing") and unit.accepted]
    if not network or not units:
        raise ValueError("Requested release has no accepted metro/rent unit for the benchmark")
    cohort = audit.snapshot.candidates(units[0])
    if not cohort:
        raise ValueError("Requested release contains an empty qualified cohort")
    rents = [home.rent for home in cohort]
    scenarios = {
        "single": _queries(city, layout, network, rents, count, seed, False),
        "couple": _queries(city, layout, network, rents, count, seed, True),
        "static_hit": [None] * count, "heatmap": [None] * count,
    }
    heatmap_path = f"/api/v1/cities/{city_id}/heatmap?room_type={layout}"
    app = create_app(data_dir=audit.directory, registry=registry, release_source=audit, clock=audit.today)
    cache = PublicStaticCache(app)
    with TestClient(cache) as client:
        # Warm imports, SQL readers and all request paths before recording latency.
        client.get(cache.path).raise_for_status()
        client.get(heatmap_path).raise_for_status()
        for kind in ("single", "couple"):
            client.post("/api/v1/optimize", json=scenarios[kind][0])
        measurements = [
            _measure(client, kind, concurrency, scenarios[kind], heatmap_path)
            for concurrency in concurrencies for kind in WORKLOADS
        ]
    memory, peak, cpus = _system_resources()
    return {
        "schema_version": 1, "measured_at": audit.now.isoformat(),
        "measurement_layer": "in_process_asgi", "cache_layer": "version_pinned_public_http_response",
        "python": platform.python_version(),
        "dependencies": {key: version(key) for key in ("fastapi", "pydantic", "numpy", "h3", "httpx")},
        "release": release,
        "machine": {"platform": platform.platform(), "cpu_model": platform.processor() or platform.machine(),
                    "logical_cpus": os.cpu_count() or 1, "effective_cpus": cpus,
                    "memory_mb": memory, "target": "2C4G", "matches_target": matches_target(cpus, memory)},
        "matrix_stations": len(network.stations),
        "matrix_states": len(network.graph.states) if network.graph else len(network.stations),
        "peak_rss_mb": peak, "query_seed": seed, "measurements": measurements,
    }


def summarize(report, reasons):
    release, machine = report["release"], report["machine"]
    lines = ["# 发布性能报告", "", f"版本 {release['release_id']}，城市 {release['city']}，户型 {release['layout']}。", "",
             f"实测 {machine['effective_cpus']} 逻辑核、{machine['memory_mb']:.0f} MiB，进程峰值 RSS {report['peak_rss_mb']:.1f} MiB。",
             f"合格小区 {release['qualified_communities']}，物理站 {report['matrix_stations']}，状态 {report['matrix_states']}。",
             "测量层为进程内 ASGI。静态命中使用固定版本的公共 HTTP 响应缓存。", "",
             "|场景|并发|请求数|P50 ms|P95 ms|P99 ms|失败|缓存命中|",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for row in report["measurements"]:
        lines.append(f"|{row['workload']}|{row['concurrency']}|{row['samples']}|{row['p50_ms']:.2f}|"
                     f"{row['p95_ms']:.2f}|{row['p99_ms']:.2f}|{sum(row['failure_counts'].values())}|{row['cache_hits']}|")
    lines.extend(["", "验收通过。" if not reasons else "验收未通过。", *[f"- {reason}" for reason in reasons], ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    run = modes.add_parser("run")
    run.add_argument("--queries", type=int, default=200)
    run.add_argument("--concurrency", type=int, nargs="+", default=[1, 5])
    run.add_argument("--seed", type=int, default=42)
    run.add_argument("--markdown", type=Path, required=True)
    run.add_argument("--fixture", action="store_true", help="Always classify the input as non-production")
    verify = modes.add_parser("verify")
    for mode in (run, verify):
        mode.add_argument("--releases-dir", type=Path, required=mode is run)
        mode.add_argument("--release-id")
        mode.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
        mode.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_REGISTRY)
        mode.add_argument("--city", required=mode is run)
        mode.add_argument("--layout", choices=("1br", "2br", "3br"), required=mode is run)
        mode.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        audit = None
        if args.releases_dir:
            if not args.city or not args.layout:
                raise ValueError("Release comparison requires --city and --layout")
            registry = CityConfigRegistry.load(args.config_dir)
            audit = open_release(args.releases_dir, args.release_id, registry, SourceRegistry.load(args.sources),
                                 fixture=getattr(args, "fixture", False))
        if args.mode == "verify":
            evidence = audit.metadata(registry[args.city], args.layout) if audit else None
            reasons = verify_report_file(args.report, expected_release=evidence)
            print(json.dumps({"passed": not reasons, "errors": reasons}, ensure_ascii=False))
            return int(bool(reasons))
        protect_outputs(args.releases_dir, args.report, args.markdown, inputs=(args.sources,))
        report = benchmark(audit, registry, args.city, args.layout, count=args.queries,
                           concurrencies=args.concurrency, seed=args.seed)
        reasons = validate_report(report)
        write_artifact(args.report, report)
        summary = summarize(report, reasons)
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(summary, encoding="utf-8")
        print(json.dumps({"passed": not reasons, "errors": reasons}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, LookupError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
