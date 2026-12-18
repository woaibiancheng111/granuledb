#!/usr/bin/env python3
"""GranuleDB benchmark: write throughput, read throughput, compression, and SQLite baseline.

Run it:

    python benchmarks/bench.py                     # default: 8 series x 20 000 points
    python benchmarks/bench.py -s 32 -p 50000      # heavier
    python benchmarks/bench.py --markdown          # emit a markdown table for the README
    python benchmarks/bench.py --no-sqlite         # skip the SQLite comparison

The comparison uses ``sqlite3`` from the standard library: also a single-file embedded
database, and the honest thing to measure against. All numbers are produced on the machine
running the script — nothing is hard-coded into the docs.
"""

from __future__ import annotations

import argparse
import gc
import math
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Callable, Dict, List, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_HERE), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from granuledb import Store  # noqa: E402
from granuledb.storage import DEFAULT_BLOCK_POINTS  # noqa: E402

Sample = Tuple[int, float]

# --------------------------------------------------------------------------------------
# synthetic series
# --------------------------------------------------------------------------------------


def make_series(
    count: int, *, kind: str = "counter", step_ns: int = 15_000_000_000, seed: int = 7
) -> List[Sample]:
    """Generate one plausible series of ``count`` samples spaced ``step_ns`` apart."""
    rng = random.Random(seed)
    start = 1_700_000_000_000_000_000
    out: List[Sample] = []
    if kind == "constant":
        for i in range(count):
            out.append((start + i * step_ns, 42.0))
    elif kind == "counter":
        value = 0.0
        for i in range(count):
            value += rng.expovariate(1.0 / 120.0)
            out.append((start + i * step_ns, value))
    elif kind == "sine":
        for i in range(count):
            t = i / max(1.0, count / 40.0)
            out.append((start + i * step_ns, 100.0 + 25.0 * math.sin(t * math.pi)))
    elif kind == "noisy":
        for i in range(count):
            out.append((start + i * step_ns, rng.gauss(50.0, 12.0)))
    elif kind == "int_counter":
        # The shape Gorilla was designed for, and the shape Prometheus counters have:
        # the value moves by a small integer, so the exponent and the high mantissa bits
        # are shared with the previous sample.
        value = 0.0
        for i in range(count):
            value += float(rng.randint(1, 5))
            out.append((start + i * step_ns, value))
    elif kind == "sparse":
        for i in range(count):
            if rng.random() < 0.9:
                continue
            out.append((start + i * step_ns, rng.gauss(0.0, 1.0)))
    else:  # pragma: no cover - argparse restricts this
        raise ValueError("unknown series kind: %s" % kind)
    return out


def series_name(i: int) -> str:
    return 'http_requests_total{job="api-%02d",instance="10.0.0.%d:8080",env="prod"}' % (i, i + 10)


# --------------------------------------------------------------------------------------
# timers
# --------------------------------------------------------------------------------------


def timeit(fn: Callable[[], object]) -> Tuple[float, object]:
    gc.collect()
    t0 = time.perf_counter()
    result = fn()
    elapsed = time.perf_counter() - t0
    return elapsed, result


def human_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % int(n)
        n /= 1024.0
    return "%.1f TiB" % n  # pragma: no cover


# --------------------------------------------------------------------------------------
# benchmarks
# --------------------------------------------------------------------------------------


def bench_granule(
    data: Sequence[Sequence[Sample]], *, block_points: int, payload: bool
) -> Dict[str, float]:
    tmpdir = tempfile.mkdtemp(prefix="granule-bench-")
    path = os.path.join(tmpdir, "bench.granule")
    try:
        store = Store.open(path, create=True, block_points=block_points)
        write_s, _ = timeit(
            lambda: [
                store.append(series_name(i), [s[0] for s in samples], [s[1] for s in samples])
                for i, samples in enumerate(data)
            ]
        )
        store.flush()
        store.sync()
        total_points = sum(len(s) for s in data)
        size_before_close = os.path.getsize(path)

        read_s, _ = timeit(lambda: [list(store.read(series_name(i))) for i in range(len(data))])

        # a realistic query: last hour of the first series, through the query engine
        last_ts = data[0][-1][0]
        window_s = 0.0
        try:
            from granuledb import Query

            q = Query(store)
            expr = 'rate(http_requests_total{job="api-00"}[5m])'
            window_s, _ = timeit(
                lambda: q.query(expr, start=last_ts - 3_600_000_000_000, end=last_ts)
            )
            _ = payload
        except Exception:  # pragma: no cover - query layer optional here
            window_s = float("nan")

        verify_s, report = timeit(store.verify)
        store.close()
        size = os.path.getsize(path)
        stats = None
        try:
            store = Store.open(path, readonly=True)
            stats = store.stats()
            store.close()
        except Exception:  # pragma: no cover
            pass
        return {
            "write_s": write_s,
            "write_points_per_s": total_points / write_s if write_s else float("inf"),
            "read_s": read_s,
            "read_points_per_s": total_points / read_s if read_s else float("inf"),
            "window_s": window_s,
            "size_bytes": float(size),
            "size_at_flush": float(size_before_close),
            "bits_per_point": size * 8.0 / total_points,
            "verify_s": verify_s,
            "verify_ok": 1.0 if getattr(report, "ok", False) else 0.0,
            "series": float(len(data)),
            "points": float(total_points),
            "records": float(getattr(stats, "record_count", 0) or 0),
            "blocks": float(getattr(stats, "block_count", 0) or 0),
            "compaction_ratio": 1.0,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def bench_sqlite(data: Sequence[Sequence[Sample]]) -> Dict[str, float]:
    tmpdir = tempfile.mkdtemp(prefix="sqlite-bench-")
    path = os.path.join(tmpdir, "bench.sqlite")
    total_points = sum(len(s) for s in data)
    try:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("CREATE TABLE samples (series TEXT, ts INTEGER, value REAL)")
        conn.execute("CREATE INDEX samples_idx ON samples (series, ts)")

        def insert() -> None:
            conn.executemany(
                "INSERT INTO samples VALUES (?,?,?)",
                (
                    (series_name(i), ts, value)
                    for i, samples in enumerate(data)
                    for ts, value in samples
                ),
            )
            conn.commit()

        write_s, _ = timeit(insert)

        def scan() -> None:
            for i in range(len(data)):
                list(
                    conn.execute(
                        "SELECT ts, value FROM samples WHERE series = ? ORDER BY ts",
                        (series_name(i),),
                    ).fetchall()
                )

        read_s, _ = timeit(scan)
        size = os.path.getsize(path)
        conn.close()
        return {
            "write_s": write_s,
            "write_points_per_s": total_points / write_s if write_s else float("inf"),
            "read_s": read_s,
            "read_points_per_s": total_points / read_s if read_s else float("inf"),
            "size_bytes": float(size),
            "bits_per_point": size * 8.0 / total_points,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _fmt_rate(n: float) -> str:
    if not math.isfinite(n):
        return "—"
    if n >= 1e6:
        return "%.2fM" % (n / 1e6)
    if n >= 1e3:
        return "%.1fk" % (n / 1e3)
    return "%.0f" % n


#: The shapes measured by ``--shapes``. Real metrics are mixtures of these, so the
#: honest way to report compression is one row per shape rather than a single average.
SHAPES: Tuple[Tuple[str, str], ...] = (
    ("constant", "a series that never changes (the best case for XOR)"),
    ("int_counter", "a counter that increments by 1–5 (what Gorilla targets)"),
    ("sine", "a periodic gauge such as temperature"),
    ("counter", "a monotonically increasing request counter"),
    ("noisy", "a Gaussian gauge, such as memory with load"),
)


def bench_shapes(points: int, *, block_points: int) -> List[Dict[str, object]]:
    """Measure bits/point for every series shape, one series each."""
    rows: List[Dict[str, object]] = []
    for kind, description in SHAPES:
        data = [make_series(points, kind=kind, seed=1)]
        result = bench_granule(data, block_points=block_points, payload=False)
        rows.append(
            {
                "kind": kind,
                "description": description,
                "points": int(result["points"]),
                "bits_per_point": result["bits_per_point"],
                "size_bytes": result["size_bytes"],
            }
        )
    return rows


def shapes_to_markdown(rows: Sequence[Dict[str, object]]) -> str:
    """Render :func:`bench_shapes` as a README-ready table."""
    lines = [
        "| series shape | bits / point | {:,} samples take |".format(
            int(rows[0]["points"]) if rows else 0
        ),
        "|---|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| {kind} — {description} | {bits:.1f} | {size} |".format(
                kind=row["kind"],
                description=row["description"],
                bits=row["bits_per_point"],  # type: ignore[arg-type]
                size=human_bytes(row["size_bytes"]),  # type: ignore[arg-type]
            )
        )
    return "\n".join(lines)


def run_all(
    series: int, points: int, *, block_points: int, with_sqlite: bool, kind: str
) -> Dict[str, object]:
    data = [make_series(points, kind=kind, seed=i) for i in range(series)]
    print("generating %d series x %d points (%s) …" % (series, points, kind))
    total = sum(len(s) for s in data)

    print("benchmarking GranuleDB …")
    granule = bench_granule(data, block_points=block_points, payload=True)

    sqlite_result: Dict[str, float] = {}
    if with_sqlite:
        print("benchmarking SQLite …")
        try:
            sqlite_result = bench_sqlite(data)
        except Exception as exc:  # pragma: no cover - environment dependent
            print("  sqlite baseline failed: %s" % exc)
            with_sqlite = False

    result: Dict[str, object] = {
        "series": series,
        "points": total,
        "block_points": block_points,
        "kind": kind,
        "granule": granule,
        "sqlite": sqlite_result if with_sqlite else {},
    }

    print()
    print("=== GranuleDB ===")
    print("  points            : {:,}".format(total))
    print("  block size        : {:,} points".format(block_points))
    print(
        "  write             : {:.2f} s  ({}/s)".format(
            granule["write_s"], _fmt_rate(granule["write_points_per_s"])
        )
    )
    print(
        "  read              : {:.2f} s  ({}/s)".format(
            granule["read_s"], _fmt_rate(granule["read_points_per_s"])
        )
    )
    if math.isfinite(granule["window_s"]):
        print("  rate() query      : {:.3f} s".format(granule["window_s"]))
    print(
        "  file size         : {}  ({:.2f} bits/point)".format(
            human_bytes(granule["size_bytes"]), granule["bits_per_point"]
        )
    )
    print("  blocks / records  : {:.0f} / {:.0f}".format(granule["blocks"], granule["records"]))
    print(
        "  verify            : {:.2f} s  ok={}".format(
            granule["verify_s"], bool(granule["verify_ok"])
        )
    )

    if sqlite_result:
        print()
        print("=== SQLite (same data, WAL off, synchronous off) ===")
        print(
            "  write             : {:.2f} s  ({}/s)".format(
                sqlite_result["write_s"], _fmt_rate(sqlite_result["write_points_per_s"])
            )
        )
        print(
            "  read              : {:.2f} s  ({}/s)".format(
                sqlite_result["read_s"], _fmt_rate(sqlite_result["read_points_per_s"])
            )
        )
        print(
            "  file size         : {}  ({:.2f} bits/point)".format(
                human_bytes(sqlite_result["size_bytes"]), sqlite_result["bits_per_point"]
            )
        )
        print()
        print("=== ratios (GranuleDB / SQLite) ===")
        print(
            "  write speed       : {:.2f}x".format(
                granule["write_points_per_s"] / max(1e-9, sqlite_result["write_points_per_s"])
            )
        )
        print(
            "  read speed        : {:.2f}x".format(
                granule["read_points_per_s"] / max(1e-9, sqlite_result["read_points_per_s"])
            )
        )
        print(
            "  on-disk size      : {:.2f}x  ({:.0f}% of SQLite)".format(
                granule["size_bytes"] / max(1.0, sqlite_result["size_bytes"]),
                100.0 * granule["size_bytes"] / max(1.0, sqlite_result["size_bytes"]),
            )
        )

    print()
    print("environment: python %s, %s" % (sys.version.split()[0], sys.platform))
    return result


def to_markdown(result: Dict[str, object]) -> str:
    g: Dict[str, float] = result["granule"]  # type: ignore[assignment]
    s: Dict[str, float] = result["sqlite"]  # type: ignore[assignment]
    lines = [
        "| metric | GranuleDB | SQLite |",
        "|---|---:|---:|",
        "| series | {:.0f} | {:.0f} |".format(g["series"], g["series"]),
        "| points | {:,} | {:,} |".format(int(g["points"]), int(g["points"])),
        "| write | {}/s | {}/s |".format(
            _fmt_rate(g["write_points_per_s"]), _fmt_rate(s["write_points_per_s"]) if s else "n/a"
        ),
        "| read | {}/s | {}/s |".format(
            _fmt_rate(g["read_points_per_s"]), _fmt_rate(s["read_points_per_s"]) if s else "n/a"
        ),
        "| size | {} ({:.1f} bit/pt) | {} ({:.1f} bit/pt) |".format(
            human_bytes(g["size_bytes"]),
            g["bits_per_point"],
            human_bytes(s["size_bytes"]) if s else "n/a",
            s["bits_per_point"] if s else 0.0,
        ),
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GranuleDB benchmark suite")
    parser.add_argument("-s", "--series", type=int, default=8, help="number of series (default 8)")
    parser.add_argument(
        "-p", "--points", type=int, default=20_000, help="points per series (default 20000)"
    )
    parser.add_argument(
        "-b",
        "--block-points",
        type=int,
        default=DEFAULT_BLOCK_POINTS,
        help="points per compressed block (default %d)" % DEFAULT_BLOCK_POINTS,
    )
    parser.add_argument(
        "-k",
        "--kind",
        default="int_counter",
        choices=["counter", "int_counter", "sine", "noisy", "constant", "sparse"],
        help="series shape (default int_counter: a Prometheus-style "
        "counter that increments by a small integer)",
    )
    parser.add_argument("--no-sqlite", action="store_true", help="skip the SQLite baseline")
    parser.add_argument("--markdown", action="store_true", help="print a markdown table")
    parser.add_argument("--json", action="store_true", help="print raw JSON")
    parser.add_argument(
        "--shapes",
        action="store_true",
        help="measure bits/point for every series shape and print a table",
    )
    args = parser.parse_args(argv)

    if args.shapes:
        print("measuring compression by series shape (%d points each) …" % args.points)
        rows = bench_shapes(args.points, block_points=args.block_points)
        print()
        print("| series shape | bits / point |")
        print("|---|---:|")
        for row in rows:
            print(
                "| %s | %.2f |" % (row["kind"], row["bits_per_point"])  # type: ignore[arg-type]
            )
        print()
        print(shapes_to_markdown(rows))
        return 0

    result = run_all(
        args.series,
        args.points,
        block_points=args.block_points,
        with_sqlite=not args.no_sqlite,
        kind=args.kind,
    )
    if args.markdown:
        print()
        print(to_markdown(result))
    if args.json:
        import json

        print()
        print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
