#!/usr/bin/env python3
"""Build a realistic multi-series demo store for screenshots, docs and the TUI.

    python benchmarks/demo_store.py --path demo-store/demo.granule --series 24 --points 2000

Produces series that look like a small production fleet: HTTP counters per job, latency
histograms-as-gauges, queue depths, CPU/memory gauges, a few sparse series and one noisy
sensor. Deterministic for a given seed.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import sys
from typing import List

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_HERE), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from granuledb import Store  # noqa: E402

SECOND = 1_000_000_000
JOBS = ("api", "web", "worker", "cron", "search")
INSTANCES = ("10.0.0.11:8080", "10.0.0.12:8080", "10.0.0.13:8080")
ENVS = ("prod", "staging")


def build(path: str, *, series: int, points: int, step_s: int, seed: int) -> int:
    rng = random.Random(seed)
    end = 1_700_000_000 * SECOND
    start = end - points * step_s * SECOND
    stamps = [start + i * step_s * SECOND for i in range(points)]

    written = 0
    with Store.open(path) as store:
        for index in range(series):
            job = JOBS[index % len(JOBS)]
            instance = INSTANCES[(index // len(JOBS)) % len(INSTANCES)]
            env = ENVS[(index // (len(JOBS) * len(INSTANCES))) % len(ENVS)]
            kind = index % 6
            labels = 'job="%s",instance="%s",env="%s"' % (job, instance, env)

            if kind == 0:  # monotonic request counter with a clean slope
                name = "http_requests_total{%s}" % labels
                values: List[float] = []
                total = 0.0
                for i in range(points):
                    burst = 1.0 + (2.5 if (i // 60) % 7 == 0 else 0.0)
                    total += burst * (2.0 + rng.random())
                    values.append(total)
            elif kind == 1:  # latency gauge, p95-ish, with a daily-ish wave
                name = 'http_request_duration_ms{%s,quantile="0.95"}' % labels
                values = [
                    42.0 + 18.0 * math.sin(i / 90.0 * math.pi) + rng.gauss(0, 2.0)
                    for i in range(points)
                ]
            elif kind == 2:  # queue depth, sawtooth
                name = 'queue_depth{queue="%s-%s"}' % (job, env)
                values = [float((i * 7) % 23) for i in range(points)]
            elif kind == 3:  # cpu gauge
                name = "process_cpu_percent{%s}" % labels
                values = [max(0.0, min(100.0, 35.0 + rng.gauss(0, 9.0))) for _ in range(points)]
            elif kind == 4:  # memory gauge, slowly growing then dropped
                name = "process_resident_bytes{%s}" % labels
                base = 240.0 * 1024 * 1024
                values = []
                level = base
                for i in range(points):
                    level += rng.gauss(0, 400_000)
                    if i % 400 == 0:
                        level = base * (0.8 + rng.random() * 0.3)
                    values.append(level)
            else:  # sparse sensor, mostly absent
                name = 'sensor_temperature_celsius{site="%s"}' % job
                values = [float(20.0 + rng.gauss(0, 1.2)) for _ in range(points)]
                keep = rng.random()
                stamps_local = [ts for i, ts in enumerate(stamps) if rng.random() < 0.15]
                values_local = [v for i, v in enumerate(values) if i < len(stamps_local)][
                    : len(stamps_local)
                ]
                keep = keep  # deterministic no-op, keeps the RNG stream stable
                stamps_local = stamps_local[: len(values_local)]
                if not stamps_local:
                    continue
                written += store.append(name, stamps_local, values_local)
                continue

            written += store.append(name, stamps, values)

    return written


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a demo GranuleDB store")
    parser.add_argument("--path", default="demo-store/demo.granule", help="output store path")
    parser.add_argument("-s", "--series", type=int, default=24, help="series to create")
    parser.add_argument("-p", "--points", type=int, default=2000, help="points per series")
    parser.add_argument("--step", type=int, default=15, help="sample interval in seconds")
    parser.add_argument("--seed", type=int, default=11, help="RNG seed")
    args = parser.parse_args(argv)

    directory = os.path.dirname(os.path.abspath(args.path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    if os.path.exists(args.path):
        os.remove(args.path)
    for suffix in ("-lock", "-compact"):
        candidate = args.path + suffix
        if os.path.exists(candidate):
            os.remove(candidate)

    written = build(
        args.path,
        series=args.series,
        points=args.points,
        step_s=args.step,
        seed=args.seed,
    )
    size = os.path.getsize(args.path)
    bits = size * 8.0 / written if written else 0.0
    print("wrote %d points to %s" % (written, args.path))
    print("file size %d bytes (%.2f bits/point)" % (size, bits))

    with Store.open(args.path, readonly=True) as store:
        stats = store.stats()
        print(
            "series=%d blocks=%d records=%d"
            % (stats.series_count, stats.block_count, stats.record_count)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
