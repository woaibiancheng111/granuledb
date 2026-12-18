#!/usr/bin/env python3
"""GranuleDB quickstart — the thirty-second tour.

    python examples/quickstart.py

Creates a store in a temporary directory, writes a couple of series, reads them back,
runs a rate() query, prints an ASCII chart, and verifies the file.
"""

from __future__ import annotations

import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_HERE), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from granuledb import Query, Store  # noqa: E402
from granuledb.term.charts import braille_plot, sparkline  # noqa: E402

SECOND = 1_000_000_000


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="granule-quickstart-")
    path = os.path.join(tmpdir, "demo.granule")
    t0 = 1_700_000_000 * SECOND

    with Store.open(path) as store:
        # 10 minutes of a monotonic counter, scraped every 15 s
        ts = [t0 + i * 15 * SECOND for i in range(40)]
        values = []
        total = 0.0
        for i in range(40):
            total += 7.5 + (i % 5) * 0.4
            values.append(total)
        store.append('http_requests_total{job="api",env="prod"}', ts, values)

        # a gauge that wobbles
        gauge = [40.0 + 8.0 * ((i * i) % 11 - 5) / 5.0 for i in range(40)]
        store.append('queue_depth{queue="ingest"}', ts, gauge)

        print("wrote %d points in 2 series" % (len(ts) * 2))
        print("file size: %d bytes" % os.path.getsize(path))

    with Store.open(path, readonly=True) as store:
        print("\nseries:")
        for meta in store.series():
            print(
                "  %-48s %4d points  %s .. %s" % (meta.name, meta.points, meta.min_ts, meta.max_ts)
            )

        samples = list(store.read('queue_depth{queue="ingest"}'))
        print("\nqueue_depth sparkline:")
        print("  " + sparkline([v for _, v in samples], width=48))

        print("\nqueue_depth plot:")
        for line in braille_plot(
            list(range(len(samples))), [v for _, v in samples], width=64, height=10
        ).splitlines():
            print("  " + line)

        q = Query(store)
        result = q.query(
            'rate(http_requests_total{job="api"}[1m])',
            start=t0 + 10 * 60 * SECOND,
            end=t0 + 9 * 60 * SECOND + 600 * SECOND,
        )
        print("\nrate(http_requests_total[1m]) over %d points:" % len(result.series))
        for series in result.series:
            head = series.points[:3]
            print("  %s -> %s …" % (series.name, ", ".join("%.3f" % p.value for p in head)))

        report = store.verify()
        print(
            "\nverify: ok=%s series=%d points=%d errors=%d"
            % (report.ok, report.series_count, report.points, len(report.errors))
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
