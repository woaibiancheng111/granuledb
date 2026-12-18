# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] — 2026-12-18

First public release. Format version 1.

### Added

- **Storage engine** (`storage.py`) — an append-only single-file store with a 64-byte
  header, CRC-32C framed records (`SCHEMA`, `SERIES`, `BLOCK`, `DELETE`, `COMMIT`), an
  in-memory block index, mmap-based reads, tombstone deletes, and a non-blocking writer
  lock (`msvcrt.locking` on Windows, `fcntl.flock` elsewhere).
- **Gorilla codec** (`gorilla.py`) — bit-level delta-of-delta timestamp compression with
  six variable-length buckets and XOR float-value compression with a reusable window. Two
  escapes at the wide end (32-bit and 64-bit) because nanosecond timestamps need a wider
  delta-of-delta range than the millisecond domain Gorilla was designed for.
- **Crash recovery** — a torn tail record is detected by checksum, dropped, and truncated
  on the next writable open; the recovery suite truncates a store at thousands of byte
  offsets and asserts that no prefix raises.
- **Query engine** (`query.py`) — a PromQL-flavoured subset: selectors (`=`, `!=`, `=~`,
  `!~`, wildcard-only, range vectors), range functions (`rate`, `irate`, `increase`,
  `delta`, `deriv`, `*_over_time`), aggregation with `by`/`without`, and `topk`/`bottomk`.
  Grid evaluation with half-open windows and counter-reset handling.
- **Aggregation library** (`aggregate.py`) — pure functions over sample lists, including
  Prometheus-style extrapolated rates.
- **Terminal rendering** (`term/`) — braille plots (`line`, `area`, `dots`, `bars`),
  sparklines, histograms, heatmaps, bar charts, and a Unicode table renderer that measures
  display cells rather than code points, so CJK text aligns.
- **CLI** (`granule`) — `init`, `write`, `import`, `query`, `series`, `stats`, `verify`,
  `compact`, `chart`, `tail`, `tui`, `version`, with `table`/`json`/`csv`/`chart`/
  `sparkline` output and human-friendly time parsing.
- **Live TUI** (`tui.py`) — a curses dashboard with a rolling braille chart, a sparkline
  strip, a series table, window presets, and live refresh.
- **HTTP sidecar** (`serve.py`) — `/healthz`, `/api/v1/series`, `/api/v1/query`,
  `/api/v1/query_range`, `/api/v1/stats`, `/metrics` (Prometheus text exposition), and a
  small landing page.
- **Benchmark suite** (`benchmarks/`) — write/read throughput, bits per point, verify
  timing, and a same-data SQLite comparison.
- Zero runtime dependencies, Python 3.9 through 3.14, CI on Linux, macOS and Windows.

### Notes

- The file format is **version 1** and will remain readable across the 0.1.x line.
- The query subset is intentionally smaller than PromQL; see `docs/QUERY.md` for exactly
  what parses.

[Unreleased]: https://github.com/woaibiancheng111/granuledb/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/woaibiancheng111/granuledb/releases/tag/v0.1.0