# `granule` command reference

`granule` is the command-line front end to a single GranuleDB file. It reads and writes
one path, never a server, never a directory. Everything below is normative for the
current version (`granule version` → `granule 0.1.0 (format 1, ...)`).

```
granule [--color | --no-color] <command> [options]
```

## Exit codes

| code | meaning |
|---|---|
| `0` | success, including `query` on an empty range |
| `1` | usage error: unknown command, missing positionals, bad choice for `--format`, non-integer `--limit` |
| `2` | runtime error: missing or unreadable store, bad timestamp, bad CSV, no rows imported, `tui` without a terminal |
| `3` | `verify` found corruption |
| `130` | interrupted by `Ctrl-C` at the top level (`tail` swallows it and returns `0`) |

Usage errors come from `argparse` and print a usage line followed by
`granule: error: ...` on stderr. Every other failure is exactly one stderr line:

```
granule: <message>
```

## Colour

`--color` forces ANSI even into a pipe, `--no-color` disables it, and both may be given
before or after the subcommand. Without a flag, colour is on only when stdout is a
terminal; `NO_COLOR` in the environment disables it, `GRANULE_FORCE_COLOR` enables it.
`main()` restores both environment variables on the way out, so a process can call it
repeatedly.

## Output formats

`query` accepts `--format table|json|csv|chart|sparkline`; `series` accepts
`table|json`. `--json` is shorthand for `--format json` everywhere it is accepted.

**Precedence, highest first:** `--json`, then `--format`, then the default. So
`--format csv --json` prints JSON — a flag that can be silently out-voted is how a
script ends up parsing CSV it asked to be JSON. When neither is given the default is
`table` on a terminal and `json` everywhere else, so a pipeline never has to say
`--format json`. `--json` output is always one valid JSON document on stdout and
nothing else.

---

# Commands

## `granule init PATH`

Create the store at `PATH`, or report that it already exists. Idempotent; safe in
provisioning scripts.

```
$ granule init /var/lib/metrics/app.granule
created /var/lib/metrics/app.granule (124 B)
```

Second run prints `opened ...` instead of `created ...`.

## `granule write PATH --series NAME [--label K=V ...] --point TS=VALUE ...`

Append points to one series. `--label` folds labels into the canonical series name with
`series.format_series_name`, so `--series cpu --label host=web-1` writes
`cpu{host="web-1"}`. `--point` is repeatable; `TS` accepts any timestamp literal (see
[Time literals](#time-literals)) and values accept `nan`, `inf`, and scientific
notation. Points are sorted before they reach the store, and duplicate timestamps
collapse with the last one winning.

```
$ granule write db.granule --series cpu --label host=web-1 \
    --point 2024-01-02T03:04:05Z=1.5 \
    --point 2024-01-02T03:04:20Z=2.0
wrote 2 points to cpu{host="web-1"}
```

`--stdin` reads JSON Lines instead, one object per line, and rejects the flags above:

```json
{"series": "cpu", "labels": {"host": "web-1"}, "ts": 1704164645, "value": 1.5}
{"series": "cpu", "labels": null, "ts": "2024-01-02T03:04:20Z", "value": 2.0}
```

A line may also be one object carrying `{"batch": [ ...records... ]}`. `labels` may be
`null` or omitted. `ts` may be an integer or any timestamp string; `value` may be a
number or a numeric string. Blank lines are skipped. Bad lines are counted, reported on
stderr with their line number, and do not abort the good ones. The success line goes to
stdout, the per-line diagnostics and the tally to stderr. The two streams are separate, so
which one you see first depends on buffering — here they are shown separately:

```
$ granule write db.granule --stdin < points.jsonl     # stdout
wrote 1.2k points to 3 series

$ granule write db.granule --stdin < points.jsonl     # stderr
granule: line 1205: invalid JSON (Expecting property name enclosed in double quotes)
granule: line 1206: missing or empty 'series'
granule: 2 row(s) rejected, 1204 accepted
```

Counts go through `human_si`, so four-digit totals render as `1.2k`.

If nothing at all survives validation, exit code is `2` and nothing is written.

## `granule import PATH FILE [options]`

Bulk-load a CSV (or TSV, or anything `,;\t|`-delimited). Reads `-` from stdin. Handles
quoted fields, embedded commas and embedded newlines through the `csv` module.

| flag | meaning |
|---|---|
| `--ts-col COL` | timestamp column, by name or 0-based index (default: first column) |
| `--value-col COL` | value column (default: second column) |
| `--series-col COL` | series column (default: third column, unless `--series` is given) |
| `--label-cols COLS` | comma-separated columns turned into labels, named after the header (or `labelN` without one) |
| `--series NAME` | constant series name for every row |
| `--label K=V` | constant label for every row, repeatable |
| `--delimiter CHAR` | force a delimiter instead of sniffing |
| `--no-header` | treat the first row as data |

The header is sniffed: it is a header when a cell matches a known name (`ts`, `time`,
`value`, `v`, `series`, `name`, `metric`, ...) or when the first cell does not parse as a
timestamp. Column names are matched case-insensitively. With neither a series column nor
`--series`, the file stem becomes the series name, sanitised to `[0-9a-zA-Z_:]`.

```
$ cat cpu.csv
ts,value,series,host
2024-01-02T09:00:00Z,1,cpu,web-2
2024-01-02T09:00:15Z,2,cpu,web-2

$ granule import db.granule cpu.csv --label-cols host
imported 2 rows (2 points, 1 series)
```

Rejections are per row and do not stop the import. The success line is on stdout; on
stderr the first five rejected rows are echoed with their line number, then only the
tally:

```
$ granule import db.granule cpu.csv                   # stdout
imported 998 rows (998 points, 1 series)

$ granule import db.granule cpu.csv                   # stderr
granule: line 1000: cannot parse timestamp 'bogus'
granule: line 1001: invalid number 'notanumber'
granule: 2 row(s) rejected
```

Zero successful rows exits `2` with `nothing imported from ...`.

## `granule query PATH EXPR [--start TIME] [--end TIME] [--step DUR] [--format FMT] [--limit N]`

Evaluate a PromQL-subset expression (see [`QUERY.md`](QUERY.md)) over a time window and
render the result.

`--start` defaults to `now-1h`, `--end` to `now`, both inclusive.

The range is evaluated on a grid: `start, start+step, start+2*step, ...` up to and
including `end`. When `--step` is omitted it is derived from the range as
`(end-start)//500` clamped to at least 1s. **An instant selector returns the last sample
in `(t-lookback, t]` reported at the grid instant, not at the sample's stored
timestamp** — so a two-day range with no `--step` collapses to roughly 500 points, and
timestamps in the result are evaluation instants. Pass an explicit `--step` (or use
`series`/`stats`, which read storage directly) when you need one output row per stored
sample.

`--limit` caps the number of returned series; when it bites, the JSON `warnings` array
gets `series limit reached` and the table format prints `granule: warning: ...` on
stderr.

### `--format table` (default on a terminal)

```
$ granule query db.granule cpu --start 2024-01-02T03:04:05Z --end 2024-01-02T04:04:05Z --step 1m
╭───────────────────┬───────┬────────┬──────────────────────┬──────────────────────╮
│ SERIES            │  LAST │ POINTS │ MIN TS               │ MAX TS               │
├───────────────────┼───────┼────────┼──────────────────────┼──────────────────────┤
│ cpu{host="web-1"} │ 2.938 │     61 │ 2024-01-02T03:04:05Z │ 2024-01-02T04:04:05Z │
╰───────────────────┴───────┴────────┴──────────────────────┴──────────────────────╯
```

`LAST` is the value at the last grid instant, `POINTS` the number of grid instants with
data, and `MIN TS`/`MAX TS` the first and last of them.

### `--format json`

`QueryResult.to_dict()`: non-finite floats are encoded as `"NaN"`, `"+Inf"`, `"-Inf"` so
the document is always strict JSON.

```json
{"expr": "cpu", "start": 1704164645000000000, "end": 1704164765000000000,
 "step": 60000000000, "warnings": [],
 "series": [{"name": "cpu{host=\"web-1\"}", "metric": "cpu",
             "labels": {"host": "web-1"},
             "points": [{"ts": 1704164645000000000, "value": 2.0},
                        {"ts": 1704164705000000000, "value": 13.25},
                        {"ts": 1704164765000000000, "value": 9.5}]}]}
```

### `--format csv`

Long format, always this header, one row per point, `\n` line endings:

```csv
series,ts,value
"cpu{host=""web-1""}",1704164645000000000,2
"cpu{host=""web-1""}",1704164705000000000,13.25
"cpu{host=""web-1""}",1704164765000000000,9.5
```

`ts` is integer nanoseconds. Values go through `fmt_value`, so `2.0` prints as `2`.

### `--format chart` / `sparkline`

```
$ granule query db.granule cpu --start 2024-01-02T03:04:05Z --end 2024-01-02T04:04:05Z --step 1m --format sparkline
cpu{host="web-1"}  ▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▃▁█▆▂
```

`sparkline` prints one line per series. `chart` plots the **first** series with
`braille_plot`, and if the result holds more than one series prints
`(N more series not shown)` underneath. `granule chart` is the same plot with explicit
`--width`, `--height`, `--style line|area|dots|bars`.

## `granule series PATH [--match SUBSTR] [--format table|json] [--limit N]`

List series metadata read straight from storage, sorted by name. `--match` is a
case-insensitive substring filter on the canonical name.

```
$ granule series db.granule --format table
╭──────────────────────────────┬────────┬────────┬─────────┬──────────────────────┬──────────────────────╮
│ SERIES                       │ POINTS │ BLOCKS │    SIZE │ MIN TS               │ MAX TS               │
├──────────────────────────────┼────────┼────────┼─────────┼──────────────────────┼──────────────────────┤
│ cpu{host="web-1"}            │    240 │      1 │ 1.8 KiB │ 2024-01-02T03:04:05Z │ 2024-01-02T04:03:50Z │
│ mem_used_ratio{host="web-1"} │    240 │      1 │ 1.8 KiB │ 2024-01-02T03:04:05Z │ 2024-01-02T04:03:50Z │
╰──────────────────────────────┴────────┴────────┴─────────┴──────────────────────┴──────────────────────╯
2 series
```

JSON form is `SeriesMeta.to_dict()`:

```json
[{"name": "cpu{host=\"web-1\"}", "metric": "cpu", "labels": {"host": "web-1"},
  "points": 240, "blocks": 1, "size_bytes": 1826,
  "min_ts": 1704164645000000000, "max_ts": 1704168230000000000},
 {"name": "mem_used_ratio{host=\"web-1\"}", "metric": "mem_used_ratio",
  "labels": {"host": "web-1"}, "points": 240, "blocks": 1, "size_bytes": 1872,
  "min_ts": 1704164645000000000, "max_ts": 1704168230000000000}]
```

Empty store: `(no series)` in table format, `[]` in JSON. Both exit `0`.

## `granule stats PATH [--json]`

One-screen store summary. Reads readonly and does not grow the file.

```
$ granule stats db.granule
granule stats  db.granule
╭────────────┬──────────────────────────────╮
│ FIELD      │ VALUE                        │
├────────────┼──────────────────────────────┤
│ path       │ db.granule                   │
│ format     │ v1                           │
│ created    │ 2026-12-18T15:10:24.6637817Z │
│ size       │ 3.8 KiB                      │
│ series     │ 2                            │
│ blocks     │ 2                            │
│ records    │ 7                            │
│ points     │ 480                          │
│ deleted    │ 0                            │
│ span       │ 59m45s                       │
│ bits/point │ 64.33                        │
│ lock       │ reader                       │
╰────────────┴──────────────────────────────╯
```

`span` is `human_duration(max_ts - min_ts)`, `-` when the store is empty.
`bits/point` is `size_bytes * 8 / max(points, 1)`, so it stays finite on an empty store.
`lock` is the current lock state (`reader` while a readonly handle is held).

`--json` prints `StoreStats.to_dict()`:

```json
{"path": "db.granule", "format_version": 1, "created_ns": 1797606624663781700,
 "series_count": 2, "block_count": 2, "record_count": 7, "points": 480,
 "size_bytes": 3860, "min_ts": 1704164645000000000,
 "max_ts": 1704168230000000000, "deleted_points": 0, "lock_state": "reader"}
```

## `granule verify PATH [--shallow] [--json]`

Re-read every record, decode every block, check every checksum. `--shallow` skips block
decoding and only walks record headers. **Exits `3` when it finds corruption.**

```
$ granule verify db.granule
db.granule  ok  1.0ms
╭─────────┬───────╮
│ FIELD   │ VALUE │
├─────────┼───────┤
│ records │ 7     │
│ series  │ 2     │
│ blocks  │ 2     │
│ points  │ 480   │
│ wasted  │ 0 B   │
╰─────────┴───────╯
```

A corrupted store swaps the verdict and lists what it found:

```
$ granule verify bad.granule
bad.granule  CORRUPT  1.0ms
╭─────────┬───────╮
│ FIELD   │ VALUE │
├─────────┼───────┤
│ records │ 6     │
│ series  │ 2     │
│ blocks  │ 2     │
│ points  │ 480   │
│ wasted  │ 38 B  │
╰─────────┴───────╯
  error: checksum mismatch at offset 3822: stored 0x3BECFBC1, computed 0xBD60BF58
```

`errors` (red) and `repairs` (yellow) are also in the `--json` document, which returns
the same exit code:

```json
{"ok": false, "header_ok": true, "record_count": 6, "series_count": 2,
 "block_count": 2, "points": 480, "wasted_bytes": 38,
 "errors": ["checksum mismatch at offset 3822: stored 0x3BECFBC1, computed 0xBD60BF58"],
 "repairs": [], "duration_ms": 1.0014}
```

## `granule compact PATH [--target PATH] [--json]`

Rewrite the store, dropping tombstones and re-encoding blocks.

Without `--target`, the store is compacted in place. With `--target`, the original is
left untouched: it is copied to a temporary sibling, that copy is compacted, and the
result is moved onto `--target`.

```
$ granule compact db-copy.granule
compacted db-copy.granule
╭──────────┬─────────────╮
│ FIELD    │ VALUE       │
├──────────┼─────────────┤
│ before   │ 3.8 KiB     │
│ after    │ 3.7 KiB     │
│ saved    │ 38 B (1.0%) │
│ series   │ 2           │
│ blocks   │ 2           │
│ points   │ 480         │
│ records  │ 7 -> 6      │
│ duration │ 8.3ms       │
╰──────────┴─────────────╯
```

`--json` prints `CompactReport.to_dict()`, whose `output_path` and `after_bytes` always
describe the file that was actually written.

## `granule chart PATH EXPR [time flags] [--width W] [--height H] [--style S]`

Braille plot of the first matching series. `--width` is clamped to `8..400` (default 72),
`--height` to `3..100` (default 16), `--style` is `line` (default), `area`, `dots`, or
`bars`. Empty range prints `no data for <expr>` and exits `0`.

```
$ granule chart db.granule cpu --start 2024-01-02T03:04:05Z --end 2024-01-02T04:04:05Z --step 1m --width 48 --height 8
cpu{host="web-1"}
   13.25│⠀⡇⠀⠀⣇⠀⠀⣇⠀⠀⢸⠀⠀⢸⠀⠀⢸⡀⠀⠀⡇⠀⠀⣇⠀⠀⣇⠀⠀⢸⠀⠀⢸⠀⠀⢸⡀⠀⠀⡇⠀⠀⣇⠀⠀⣇⠀⠀
  11.375│⢀⢷⠀⢀⠿⡀⠀⡿⡀⠀⡸⡆⠀⡸⡆⠀⢸⢇⠀⢀⢷⠀⢀⠿⡀⠀⡿⡀⠀⡸⡆⠀⡸⡆⠀⢸⢇⠀⢀⢷⠀⢀⠿⡀⠀⡿⡀⠀
     9.5│⢸⢸⠀⢸⠀⡇⠀⡇⡇⠀⡇⡇⠀⡇⡇⠀⢸⢸⠀⢸⢸⠀⢸⠀⡇⠀⡇⡇⠀⡇⡇⠀⡇⡇⠀⢸⢸⠀⢸⢸⠀⢸⠀⡇⠀⡇⡇⠀
   7.625│⢸⠀⡇⢸⠀⢣⢠⠃⢣⠀⡇⢸⠀⡇⢸⠀⡜⠘⡄⢸⠀⡇⢸⠀⢣⢠⠃⢣⠀⡇⢸⠀⡇⢸⠀⡜⠘⡄⢸⠀⡇⢸⠀⢣⢠⠃⢣⠀
    5.75│⢸⠀⢸⢸⠀⢸⢸⠀⢸⠀⡇⠀⡇⡇⠀⡇⡇⠀⡇⢸⠀⢸⢸⠀⢸⢸⠀⢸⠀⡇⠀⡇⡇⠀⡇⡇⠀⡇⢸⠀⢸⢸⠀⢸⢸⠀⢸⠀
   3.875│⡎⠀⠸⡎⠀⠈⣾⠀⠈⣶⠁⠀⢷⠁⠀⢱⡇⠀⢱⡎⠀⠸⡎⠀⠈⣾⠀⠈⣶⠁⠀⢷⠁⠀⢱⡇⠀⢱⡎⠀⠸⡎⠀⠈⣾⠀⠀⡇
       2│⡇⠀⠀⡇⠀⠀⢹⠀⠀⢹⠀⠀⢸⠀⠀⠈⡇⠀⠈⡇⠀⠀⡇⠀⠀⢹⠀⠀⢹⠀⠀⢸⠀⠀⠈⡇⠀⠈⡇⠀⠀⡇⠀⠀⢹⠀⠀⠘
         0                                             60
```

## `granule tail PATH EXPR [--interval DUR] [--count N]`

`EXPR` is **required** — `granule tail db.granule` with no expression is a usage error
(exit `1`, `error: the following arguments are required: EXPR`). Pass what you want to
watch, usually a bare series name.

Poll an instant query every `--interval` (default `1s`) and print the newest sample of
each matching series, provided its reported timestamp is newer than the last one printed
for that series. The reported timestamp is the **poll instant**, not the stored sample
time: an instant query evaluates at "now" and reports the last sample inside its
lookback window at that instant. A store that has not received a new point therefore
still prints one line per poll, with the value repeated and a fresh timestamp.

```
$ granule tail live.granule cpu --interval 200ms --count 2
2026-12-18T15:13:50.0416546Z  cpu{host="web-1"}  3.6
2026-12-18T15:13:50.2422999Z  cpu{host="web-1"}  3.6
```

Two polls of an idle store: the value repeats, the timestamp advances.

`Ctrl-C` returns `0`. `--count N` stops after `N` polls, which makes the command testable
and scriptable; `--count 0` prints nothing and returns immediately. A non-positive
`--interval` is rejected with exit `2`.

## `granule tui PATH [--expr EXPR]`

Hand the terminal to the curses dashboard described in [`TUI.md`](TUI.md). When stdout is
not a terminal it prints a hint and exits `2`:

```
granule: tui needs a terminal; try 'granule query PATH EXPR --format chart' instead
```

## `granule version` / `granule --version`

```
$ granule version
granule 0.1.0 (format 1, python 3.12.10)
```

## What is *not* a subcommand

The HTTP sidecar is a module, not a `granule` subcommand: run
`python -m granuledb.serve PATH` and see [`ARCHITECTURE.md`](ARCHITECTURE.md). There is
no `granule serve`, and no `granule` command opens a socket.

---

## Time literals

`--start`, `--end`, `--point TS=...`, a CSV timestamp cell, and a JSON Lines `"ts"` all
accept the same grammar.

**Absolute — RFC 3339 / ISO 8601.** `2024-01-02T03:04:05Z`, `2024-01-02T03:04:05+08:00`,
`2024-01-02T03:04:05.123456789Z`, `2024-01-02 03:04:05Z` (a space instead of `T`), and
date-only `2024-01-02`, which means **midnight UTC**. Fractional digits are read
manually, so all nine nanosecond digits survive:

```
$ granule query db.granule cpu --start 2024-01-02T03:04:05.123456789Z --end 2024-01-02T04:00:00Z
```

**Absolute — bare numbers.** A bare integer is disambiguated by magnitude:

| magnitude | unit |
|---|---|
| `<= 1e10` | seconds |
| `<= 1e13` | milliseconds |
| `<= 1e16` | microseconds |
| otherwise | nanoseconds |

Because the ceiling is inclusive, the last usable seconds-scale literal is `9223372036`
(`9223372036000000000` ns fits int64; the next second, `9223372037`, would overflow).

Float seconds are accepted too (`1700000000.5`).

**Relative.** Exactly three forms: `now`, `now±DUR`, `±DUR`. `now` is injectable through
the Python API for reproducible tests.

```
--start now-15m
--start=-90m
--end   now+1h
--point 15m_ago=1.5   # not supported -- only the three forms above
```

**Signs.** The settled rule: a leading `+`/`-` **with a unit** is relative; a bare
negative number **without** a unit is absolute. So `-90m` is ninety minutes before now,
while `-1700000000` is 1.7e9 seconds before the epoch and `-1.25` is -1.25 seconds.

A literal that starts with `-` must be attached with `=` because `argparse` would
otherwise read it as a flag:

```
$ granule query db.granule cpu --start=-90m --end now        # works
$ granule query db.granule cpu --start -90m --end now        # usage error, exit 1
$ granule write db.granule --series neg --point=-1700000000=1.5
```

`--start now-15m` needs no `=` because it does not begin with `-`.

**Out-of-range values are rejected, not wrapped.** A 64-bit signed nanosecond range
cannot hold every magnitude the heuristic accepts: `10000000000000` sits at the
millisecond ceiling, so it would be scaled to `1e19` ns, and it is refused rather than
silently truncated:

```
granule: timestamp '10000000000000' is outside the 64-bit nanosecond range
```

The same applies to `parse_time("9223372037")` (one past the seconds ceiling), to any ISO
literal outside `1677-09-21T00:12:44Z .. 2262-04-11T23:47:16Z`, and to relative offsets
whose result lands outside the range. Exit code `2`.

**Duration literals** (`--step`, `--interval`) take `ms`, `s`, `m`, `h`, `d`, `w` and may
compound: `1h30m20s`, `250ms`, `2w`. No months. Zero, negative, and unknown units are
rejected with a `TimeParseError` (exit `2`).

`format_time` renders timestamps in three ways: `iso` (default,
`2024-01-02T03:04:05.123Z`, trailing zeros trimmed, always UTC), `unix` (integer
seconds), `unix_ms` (integer milliseconds), and `rel` (`3m ago`, `in 2h`, `now`).

## Sizes

`parse_size` accepts `10MiB`, `512k`, `1.5GB`. The `iB` forms are binary
(KiB/MiB/GiB/TiB = 1024^n); the plain forms are decimal (KB/MB/GB/TB = 1000^n). The
numeric part is mandatory, so `k` alone is rejected — write `1k`. Human-facing output
uses `human_bytes` (binary, IEC suffixes) or `human_si` for counts (`4 KiB`, `1.2k`).

## Matchers

Selectors accept `{label="value"}` and `{label!="value"}`. The `=~` and `!~` operators
are validated by `parse_matchers`, which turns `{a="b",c!~"d"}` into
`[("a", "=", "b"), ("c", "!~", "d")]`. See [`QUERY.md`](QUERY.md) for what the query
engine actually supports.

## Using it as a library

`granuledb.cli.main(argv=None) -> int` never calls `sys.exit`; it returns the exit code
and writes the same `granule: ...` lines to `sys.stderr`. This makes it safe to embed:

```python
from granuledb.cli import main

code = main(["stats", "db.granule", "--json"])
```

The only `SystemExit` in the package is the `if __name__ == "__main__":` guard.
