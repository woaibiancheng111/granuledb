<div align="center">

# GranuleDB

**A time-series database you can read in one long sitting.**

One data file. One process. Zero dependencies. Compressed with the same Gorilla encoding
Facebook built for in-memory monitoring — implemented in ~7 000 lines of plain Python,
across 16 modules you can finish reading.

[![CI](https://github.com/woaibiancheng111/granuledb/actions/workflows/ci.yml/badge.svg)](https://github.com/woaibiancheng111/granuledb/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.9%20%7C%203.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://github.com/woaibiancheng111/granuledb)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)
[![Format v1](https://img.shields.io/badge/format-v1-informational.svg)](docs/FORMAT.md)

</div>

---

```bash
$ pip install git+https://github.com/woaibiancheng111/granuledb
$ granule init metrics.granule
$ granule write metrics.granule --series cpu --label host=web1 --point 1700000000=41.2
$ granule chart metrics.granule 'rate(cpu{host="web1"}[5m])'

  61.4 ┤                                    ⢀⡠⠤⠒⠒⠒⠉⠉⠉⠒⠒⠤⢄⡀
       │                          ⢀⡠⠔⠒⠉⠉                 ⠈⠉⠒⠢⢄⡀
  31.9 ┤      ⢀⡠⠤⠒⠒⠉⠉⠉                         ⠈⠑⢄
       │  ⡠⠒⠉                                      ⠈⠢⢄⡀
   2.3 ┼⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤
       └────────────────────────────────────────────────────────────────────
        -1h00m            -45m              -30m              -15m       now
```

## The pitch

You have metrics. You do not want a Prometheus, a VictoriaMetrics, a TimescaleDB, or a
Kafka. You want **a file** that holds numbers over time, that you can copy to a laptop, open
in ten years, and query with a syntax you already know.

GranuleDB is that file.

| | GranuleDB | SQLite | Prometheus | DuckDB |
|---|---|---|---|---|
| runtime dependencies | **0** | 0 | a TSDB, a daemon, config | 0 |
| process model | one file, no daemon | one file | server + scrape config | embedded |
| bits per point (this bench) | **14.8** † | 1 562 (row) | ~1.3 | ~100+ |
| built for time series | **yes** | no | yes | partly |
| query language | PromQL subset | SQL | PromQL | SQL |
| crash-safe append | **yes** | yes (WAL) | yes | yes |
| install size | 109 KB wheel, pure Python | ~1 MB C | ~100 MB binary | ~50 MB binary |
| readable in a weekend | **yes** | no | no | no |

If you need replication, sharding, alerting, or a decade of cardinality tuning, use
Prometheus. If you need a **store** — durable, compact, queryable, inspectable — keep reading.

## Install

There is no PyPI release yet, so install straight from the repository:

```bash
pip install git+https://github.com/woaibiancheng111/granuledb
```

Python 3.9+. No compiler, no wheels, no build step — it is 16 modules of text. The install
pulls nothing but the package itself.

From a clone:

```bash
git clone https://github.com/woaibiancheng111/granuledb.git
cd granuledb
python -m pip install -e .
granule version

# the development extras add pytest, ruff and mypy
python -m pip install -e ".[dev]"
python -m pytest -q
```

## Sixty seconds

```python
from granuledb import Store, Query
from granuledb.series import format_series_name
from granuledb.term import sparkline

T0 = 1_700_000_000_000_000_000  # nanoseconds, like Prometheus

with Store.open("metrics.granule") as store:
    store.append(format_series_name("cpu", {"host": "web1"}), [T0], [41.2])
    store.append_many([(
        format_series_name("mem", {"host": "web1"}),
        [T0 + i * 10**9 for i in range(60)],
        [32.0 + i * 0.1 for i in range(60)],
    )])
    store.flush()

    q = Query(store)
    latest = q.instant('mem{host="web1"}', at=T0 + 59 * 10**9)
    print(latest.to_dict()["series"][0]["points"])   # [{ts: …, value: 37.9}]

    series = q.query('mem{host="web1"}', start=T0, end=T0 + 59 * 10**9)
    values = [p["value"] for p in series.to_dict()["series"][0]["points"]]
    print(sparkline(values))     # ▁▁▁▁▁▂▂▂▂▂▂▂▂▃▃▃▃▃▃▃▃▃▄▄▄▄▄▄▄▄▅▅▅▅▅▅▅▅▆▆▆▆▆▆▆▆▆▇▇▇▇▇▇▇▇█████
```

That is the whole library. `Store` owns the file; `Query` reads it. Both take nanoseconds,
and a series name is `name{label="value",…}` — the same identity PromQL uses, so nothing has
to be translated at the boundary.

## What is actually in the file

Everything is one append-only file:

```
┌──────────────┬───────────┬────────────┬──────────┬───────────┬────────────┐
│ header 64 B  │  SCHEMA   │  SERIES    │  BLOCK   │  BLOCK    │  COMMIT    │
│ magic, CRC   │ 1 per file│ 1 per name │ per 1024 │ per 1024  │ per flush  │
└──────────────┴───────────┴────────────┴──────────┴───────────┴────────────┘
```

* Every record is framed with a **CRC-32C** checksum. A torn tail record from a power loss
  is detected, reported, and truncated on the next writable open — it never raises.
* Timestamps are **delta-of-delta** encoded in six variable-width buckets; typical
  fixed-interval metrics cost **1 bit per timestamp**.
* Values are **XOR** encoded against the previous value with a reusable window; a constant
  series costs **1 bit per value**.
* Deletes are tombstones; `granule compact` rewrites the file without them.

The full byte-level spec is in [`docs/FORMAT.md`](docs/FORMAT.md), with the normative
module contract in [`docs/CONTRACT.md`](docs/CONTRACT.md).

## The terminal is the UI

```bash
granule stats metrics.granule      # sizes, compression ratio, series count
granule series metrics.granule     # every series, its points, its span
granule query metrics.granule 'sum by (host) (rate(http_requests_total[5m]))'
granule chart metrics.granule 'mem{host="web1"}'
granule tail metrics.granule 'cpu{host="web1"}'   # follow one expression as it grows
granule tui metrics.granule        # live curses dashboard
```

`query` renders as a Unicode table on a terminal and switches to JSON when piped, so
`granule query … | jq` just works. `--format` also takes `csv`, `chart`, or `sparkline`.
Tables measure **display width**, not code points, so CJK labels line up.

```
╭──────────────────┬────────┬────────┬──────────────────────────────┬──────────────────────────────╮
│ SERIES           │   LAST │ POINTS │ MIN TS                       │ MAX TS                       │
├──────────────────┼────────┼────────┼──────────────────────────────┼──────────────────────────────┤
│ cpu{host="web1"} │ 44.338 │    433 │ 2026-12-18T13:51:13.3830817Z │ 2026-12-18T14:43:03.7830817Z │
╰──────────────────┴────────┴────────┴──────────────────────────────┴──────────────────────────────╯
```

## The HTTP sidecar

The sidecar is not a `granule` subcommand; it is its own module, so the one entry point
stays a single file store CLI:

```bash
python -m granuledb.serve metrics.granule            # 127.0.0.1:8428
python -m granuledb.serve metrics.granule 0.0.0.0 9000
```

```
GET /healthz
GET /api/v1/series?match[]=cpu{host="web1"}
GET /api/v1/query?query=rate(cpu[5m])&time=1700000000
GET /api/v1/query_range?query=cpu&start=...&end=...&step=15
GET /api/v1/stats
GET /metrics                     # Prometheus text exposition
```

It is `http.server` with a JSON envelope. Read-only by default, loopback by default. Point
your Grafana Prometheus datasource at it and it mostly works.

## Benchmarks

Measured with `python benchmarks/bench.py` on this machine — Intel Core i5-14600K, Windows 11,
Python 3.12.10, single-threaded, writing into a temporary directory. The series are Prometheus
style counters that increment by a small integer.

| metric | GranuleDB | SQLite |
|---|---:|---:|
| series | 8 | 8 |
| points | 160 000 | 160 000 |
| write | 621.6k /s | 641.6k /s |
| read (full scan) | 547.3k /s | 1.84M /s |
| `rate(...[5m])` over the last hour | 3 ms | — |
| `verify` (CRC-32C pass over every record) | 0.25 s | — |
| on-disk size | **288.1 KiB** (14.8 bit/pt) | 29.8 MiB (1 562.4 bit/pt) |

† Compression depends entirely on the shape of the series, and the shape below is the one
Gorilla was designed for. Measured one series at a time, 1 000 points each:

| series shape | bits / point |
|---|---:|
| constant — a series that never changes | 4.4 |
| `int_counter` — increments by 1–5, the Prometheus case | 16.3 |
| sine — a periodic gauge such as temperature | 56.3 |
| noisy — a Gaussian gauge, such as memory under load | 60.3 |
| random-walk counter — a float that changes every sample | 61.3 |

So: **~100x smaller than SQLite** for a realistic counter, but only ~25x smaller for a noisy
gauge (1 562 / 60.3). Both numbers are in the README because a compression claim that quotes
only the best case is not a claim, it is an advertisement.

Run it yourself:

```bash
python benchmarks/bench.py                       # full comparison
python benchmarks/bench.py -s 8 -p 20000         # bigger
python benchmarks/bench.py --markdown            # paste into a README
```

## Why not just SQLite?

SQLite is magnificent and GranuleDB is not trying to replace it. The difference is what the
bytes are *for*:

* SQLite stores rows. A `(timestamp, value)` row costs ~72 bytes minimum; ten thousand
  samples cost a megabyte. GranuleDB stores the *shape* of the series, so the same ten
  thousand samples cost the same as a few hundred bytes of noise.
* SQLite's query planner does not know that timestamps are ordered and adjacent, so a range
  scan reads rows. GranuleDB's decoder reads a bitstream and stops when it passes the window.
* SQLite is a general relational engine with a boring, wonderful, enormous surface.
  GranuleDB is ~7 000 lines of code (9 900 with docstrings) you can finish reading.

Use SQLite when you need joins, transactions across tables, or SQL. Use GranuleDB when you
need to keep a million points a day for a year on a laptop and still open it in 2036.

## Design notes

* **Why one file** — [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) covers the append-only
  choice, the locking model, and the failure table.
* **Why Gorilla** — it is the cheapest known encoding for regularly spaced floats, it is
  public, and it is small enough to implement in 300 lines.
* **Why not mmap writes** — the write path is `os.pwrite`-style appends so a crash cannot
  leave the mapping in a torn state; reads use `heapq.merge` over per-block cursors.

## Project layout

```
src/granuledb/
  errors.py     exception hierarchy
  gorilla.py    bit-level codec (dod + xor)
  format.py     header/record framing, CRC-32C
  series.py     series naming, label canonicalisation, matching
  storage.py    the store: open, append, read, verify, compact
  aggregate.py  pure aggregation over sample lists
  query.py      PromQL-subset parser and evaluator
  parse.py      time/duration/size parsing and formatting
  term/         braille charts, sparklines, tables, colour
  cli.py        the `granule` command
  tui.py        curses dashboard
  serve.py      stdlib HTTP sidecar
```

Every module's exact signature is fixed by [`docs/CONTRACT.md`](docs/CONTRACT.md); the tests
are written against that contract, not against the implementation.

## Status

`0.1.0`. Format version 1 is frozen. The query subset is deliberately closed — see
[`docs/QUERY.md`](docs/QUERY.md) for the exact list of what parses and what raises.

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). The two rules that matter: **no runtime
dependencies**, and **Python 3.9 is the floor**. Security reports go to
[`SECURITY.md`](SECURITY.md), privately.

## License

MIT. See [`LICENSE`](LICENSE).
