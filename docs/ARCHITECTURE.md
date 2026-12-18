# Architecture

GranuleDB is about 7 000 lines of standard-library Python (9 900 with docstrings), spread
over 16 modules. It exists to answer one question: *how small can a usable time-series
database be?* This document explains the three ideas that make the answer **one file, one
process, zero dependencies**.

```
            ┌──────────────────────────── public surface ────────────────────────────┐
            │  CLI (granule)   TUI (curses)   HTTP (serve)   Python API (import)      │
            └───────────────┬──────────────────┬───────────────────┬─────────────────┘
                            │                  │                   │
                    ┌───────▼──────────────────▼───────────────────▼──────┐
                    │              query.py + aggregate.py               │
                    │   selectors · grid evaluation · rate() · sum by()  │
                    └───────────────────────┬────────────────────────────┘
                                            │ Store.read(series, start, end)
                    ┌───────────────────────▼────────────────────────────┐
                    │                     storage.py                     │
                    │  append buffers · block index · tombstones · lock  │
                    └───────────────────────┬────────────────────────────┘
                                            │ framed records
                    ┌───────────────────────▼────────────────────────────┐
                    │        format.py  (64B header, CRC-32C frames)     │
                    └───────────────────────┬────────────────────────────┘
                                            │ payload
                    ┌───────────────────────▼────────────────────────────┐
                    │               gorilla.py  (bit codec)              │
                    └────────────────────────────────────────────────────┘
```

## 1. One append-only file

A store is a single regular file. The first 64 bytes are a header; after that the file is a
sequence of **self-describing records**, each framed as

```
"RECD" | u8 type | u8 flags | u32 payload_len | u32 crc32c(payload) | payload
```

Why this shape:

* **No B-tree, no write-ahead log, no index file.** The record stream *is* the database.
  Reopening replays it, which rebuilds the in-memory index. For a billion points this would
  be too slow; for the range GranuleDB targets (up to a few tens of millions of points on
  one machine) a replay takes well under a second because decoding is skipped — only the
  block *headers* are read, and payloads are mmap'd lazily.
* **CRC-32C per record** (Castagnoli, the same polynomial as iSCSI and Btrfs) turns a
  power-loss tail into a local, detectable problem instead of silent corruption. A torn
  record fails its checksum, so it is dropped and the file is truncated to the last good
  boundary on the next writable open.
* **No `fsync` for logical consistency.** Because a record is only "there" if its CRC
  matches, an unflushed write is simply not there. `sync_on_write=True` is available for
  users who need durability across a kernel crash rather than a process crash.

Record types: `SCHEMA` (format parameters), `SERIES` (new canonical name), `BLOCK`
(compressed points), `DELETE` (a tombstone interval), `COMMIT` (a flush marker with the
monotonic end offset).

## 2. Gorilla compression

Each block holds up to `block_points` (default 1024) consecutive samples for one series and
is compressed with the scheme from Facebook's Gorilla paper:

* **Timestamps** are delta-of-delta encoded with variable-length buckets
  (`0` → 1 bit, `10` → 9 bits, `110` → 12 bits, `1110` → 16 bits, `11110` → 37 bits,
  `11111` → 69 bits). Two wide escapes rather than one, because nanosecond resolution makes
  a 32-bit delta-of-delta a ±2.147-second window — narrower than real scrape jitter.
  Scraped every 15 s with ns precision, the second difference is almost always zero, so a
  timestamp costs **~1 bit**, not 64.
* **Values** are XORed with the previous value. Identical values cost 1 bit; a changed
  value records only the meaningful bits between the leading and trailing runs of zeros,
  and reuses the previous window whenever it still fits.

That is the whole trick behind the headline number. The **timestamp** of a counter scraped
every 15 s costs about 1 bit; the **value** is what the rest of the budget goes to. Measured
end to end, a Prometheus-style counter costs **14.8 bits/point** including record framing,
which is what the README table reports — so 100 million points fit in about 185 MB, and the
same data in SQLite rows takes 19.5 GB. The ratio depends entirely on the series (a constant
is 4.4 bits, a noisy gauge 60); `benchmarks/bench.py --shapes` measures every shape rather
than quoting the best one.

Blocks are immutable once written, which makes reads trivially parallel and makes the
last-writer-wins rule for duplicate timestamps a matter of block *order*, not mutation.

## 3. Locking and concurrency

* One **writer** opens the file with an exclusive OS lock (`msvcrt.locking` on Windows,
  `fcntl.flock` elsewhere), kept on a sibling `.granule-lock` file so the data file itself
  stays replaceable by compaction. A second writer gets `LockError` immediately — no
  blocking, no timeout ambiguity.
* Any number of **readers** open read-only, mmap the file, and call `refresh()` to pick up
  records appended by the writer. mmap gives readers zero-copy access to the compressed
  blocks; the page cache does the rest.
* `compact()` streams every live point into a fresh file, fsyncs it, and `os.replace`s it
  over the original — atomic on both POSIX and NTFS.

The read path does not take a lock at all. It is reading an append-only byte stream with
per-record checksums, so the worst case of racing a writer is reading one fewer record.

## Why not SQLite?

SQLite is excellent — GranuleDB ships a benchmark against it and reports the result
honestly. The difference is that SQLite stores a *row per sample*: 24 bytes of payload
before its own overhead, versus **sub-bit** per sample for a Gorilla-encoded counter.
GranuleDB also evaluates `rate(metric[5m])` in-process on decoded doubles, without SQL
parsing or a B-tree walk per query. What SQLite has that GranuleDB does not: transactions,
arbitrary schemas, `UPDATE`, mature query planning, and thirty years of hardening. Use it
when you need a database; use this when you need a *metrics file*.

## Query engine

`query.py` implements a deliberate subset of PromQL, parsed by a hand-written
recursive-descent parser:

* selectors — `metric{label="v"}`, `!=`, `=~`, `!~`, wildcard-only `{job="api"}`, range
  `[5m]`
* range functions — `rate`, `irate`, `increase`, `delta`, `deriv`, `*_over_time`, and the
  rest of `aggregate.FUNCTIONS`
* aggregation — `sum avg min max count stddev quantile` with `by (...)` / `without (...)`,
  plus `topk` / `bottomk`

Evaluation is a fixed grid `start + i·step` up to `end` inclusive. Range windows are
half-open `(t - range, t]`, so adjacent windows never double-count a sample. `rate()`
handles counter resets and extrapolates to the window edges the way Prometheus does.

Deliberately absent: `@` modifiers, subqueries, `offset`, union/`or`, recording rules, and
alerting. Those belong to a real Prometheus; a 600-line evaluator is the right size here.

## Failure model

| failure | behaviour |
|---|---|
| process killed mid-append | torn record fails CRC, dropped on next writable open |
| power loss | same, plus whatever the OS had already flushed |
| corrupt block in the middle | `verify()` reports it, reads stop at that series' block, other series unaffected |
| second writer | `LockError` at open |
| disk full | `OSError` from `append`, store remains consistent up to the last good record |
| compaction interrupted | original file untouched until `os.replace` |

The recovery test suite truncates a real store at thousands of byte offsets and asserts
that every prefix opens without raising, and that the surviving point count never increases
— the property that makes tail-torn files boring instead of catastrophic.
