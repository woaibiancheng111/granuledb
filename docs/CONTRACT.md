# GranuleDB — Internal Interface Contract (v1)

This file is **normative for every module in this repository**. If you implement or call a
module, the names, signatures and semantics below are fixed. Do not invent alternative
spellings. If something is genuinely missing, add it in your own file and document it here
is **not** allowed — flag it to the lead instead.

Repository root: the directory containing this `docs/` folder.

```
src/granuledb/
  __init__.py        public facade (LEAD)
  errors.py          exception hierarchy            (owner: core)
  gorilla.py         bit-level codec                (owner: core)
  format.py          on-disk record framing + crc   (owner: core)
  series.py          series naming / parsing        (owner: core)
  storage.py         Store engine, locking, recovery(owner: core)
  aggregate.py       pure math over samples         (owner: query)
  query.py           selector + expression engine   (owner: query)
  term/colors.py     ANSI / formatting helpers      (owner: term)
  term/charts.py     sparklines, braille plots, ... (owner: term)
  term/table.py      text tables                    (owner: term)
  term/__init__.py   re-exports                     (owner: term)
  cli.py             `granule` command line         (owner: cli)
  parse.py           time / label / size parsing    (owner: cli)
  tui.py             curses live dashboard          (owner: tui)
  serve.py           stdlib HTTP + Prometheus text  (owner: lead)
tests/
  test_*.py          see per-module test list
```

Hard rules for **every** module:

* Python **3.9+**. Every file starts with `from __future__ import annotations`.
* **Zero runtime dependencies.** Standard library only (`struct`, `mmap`, `array`, `math`,
  `os`, `threading`, `http.server`, `curses`, ...). No third-party imports anywhere in `src/`.
* No `match` statements, no `X | Y` unions evaluated at runtime, no `tomllib`.
* No printing from library code (`storage.py`, `query.py`, `gorilla.py`, `format.py`,
  `series.py`, `aggregate.py`, `term/*`). Only `cli.py`, `tui.py`, `serve.py` may print.
* Everything is typed; public functions get full annotations and a short docstring.
* Raise our own exceptions, never bare `assert` for user-facing validation.
* Tests use `pytest` and `tmp_path`. Never depend on network, wall-clock timing, or the
  current directory.

---

## Time model

All timestamps are **signed 64-bit nanoseconds since the Unix epoch** (UTC). Ranges are
**half-open** `[start, end)` in the storage layer, and **closed** `[start, end]` where a
CLI/query surface documents it as inclusive. Values are IEEE-754 `float64`.

## errors.py (owner: core)

```python
class GranuleError(Exception):
    """Base class for every error raised by this package."""

class FormatError(GranuleError):
    def __init__(self, message: str, *, offset: int | None = None) -> None
    # attributes: message: str, offset: int | None

class CorruptionError(FormatError):
    """Checksum / structural failure while reading persistent data."""

class SchemaError(GranuleError):
    """Series name / label problem."""

class LockError(GranuleError):
    """The store file is locked by another writer."""

class StoreClosedError(GranuleError):
    """Operation on a closed Store."""

class EncodingError(GranuleError):
    """Input cannot be encoded (NaN, unsorted, mismatched lengths, ...)."""

class QueryError(GranuleError):
    """Malformed selector or expression."""

class AggregationError(QueryError):
    """A function/aggregation used with the wrong arity or argument."""

class TimeParseError(GranuleError):
    """Unparsable timestamp literal."""
```

## gorilla.py (owner: core)

Self-describing block codec (Gorilla: delta-of-delta timestamps, XOR float values).

```python
def encode_block(timestamps: Sequence[int], values: Sequence[float]) -> bytes
def decode_block(data: bytes) -> tuple[list[int], list[float]]
def block_point_count(data: bytes) -> int      # read the header count only
```

Wire format produced by `encode_block` (little-endian):

```
u32  count            # >= 1
u64  first_ts         # two's complement i64, raw 64 bits
u64  first_value      # IEEE-754 bits, raw 64 bits
<count-1 × timestamp delta-of-delta codes>
<count-1 × value xor codes>
<pad to byte boundary with zero bits>
```

Timestamp delta-of-delta buckets (first delta is written **raw as 64 bits**):

| condition                      | prefix | payload                     | total bits |
|--------------------------------|--------|-----------------------------|-----------|
| `dd == 0`                      | `0`    | –                           | 1         |
| `-63 <= dd <= 64`              | `10`   | 7 bits, `dd + 63`            | 9         |
| `-255 <= dd <= 256`            | `110`  | 9 bits, `dd + 255`           | 12        |
| `-2047 <= dd <= 2048`          | `1110` | 12 bits, `dd + 2047`         | 16        |
| `-2**31 <= dd <= 2**31 - 1`    | `11110` | 32 bits, `dd` two's complement | 37     |
| otherwise                      | `11111` | 64 bits, `dd` two's complement | 69     |

The second escape is not optional. Timestamps are **nanoseconds**, so the 32-bit bucket spans
only ±2.147 **seconds** of interval change, while real monitoring data contains scrape gaps,
process restarts and interval jitter far beyond that; in the millisecond domain the published
Gorilla format used, the same 32 bits covered ±24 days. Both escapes share the `1111` stem and
the decoder reads one more bit to pick the payload width, so the four narrow buckets keep their
exact layout.

Value XOR encoding, with `prev_leading` / `prev_width` state initialised to "empty":

* `xor == 0` → single `0` bit.
* otherwise `1` bit, then:
  * if a previous window exists and `leading >= prev_leading` and
    `trailing >= prev_trailing` (so the meaningful bits fit in the stored window) →
    `0` bit + `prev_width` meaningful bits;
  * else `1` bit + 5 bits `leading` + 6 bits width code + `width` meaningful bits.
    Width code is `width & 0x3F` where `width == 64` is encoded as `0`
    (a 64-bit width only occurs for a leading that leaves 64 meaningful bits, i.e. 0/64).

Validation in `encode_block`: equal lengths, `count >= 1`, strictly increasing
timestamps, no `NaN`/`inf` values, `i64` range for timestamps, first delta that fits a signed
64-bit field, and delta-of-delta that fits 64 bits — every 32-bit value fits the wider escape,
so only the (reachable) int64 overflow of a delta-of-delta is rejected, with `EncodingError`.
`decode_block` raises
`CorruptionError` (with `offset`) on truncation, bad count, or non-increasing timestamps.

_Gorilla note_: the timestamp stream only carries deltas after the first delta, so the
decoder reconstructs `ts[i]` by cumulative summation; it must reject overflow beyond the
`i64` range.

## format.py (owner: core)

Physical file format. Header is exactly **64 bytes** at offset 0, records follow.

```
offset 0   b"GRANULEDB\x00"         10 bytes magic
offset 10  B  format_version        = 1
offset 11  B  flags                 bit0: 1 = clean shutdown marker
offset 12  I  header_crc32c         crc32c of bytes [0, 12)
offset 16  Q  created_ns            i64 nanos
offset 24  Q  record_count_hint     0 is fine (advisory)
offset 32  32 bytes reserved (zero)
```

Record framing:

```
b"RECD"    4 bytes magic
B          record type   1=SCHEMA 2=SERIES 3=BLOCK 4=DELETE 5=COMMIT
B          flags        reserved, write 0
I          payload length (u32, must be <= 1 << 30)
I          crc32c of the payload (u32)
<payload>
```

```python
MAGIC: bytes = b"GRANULEDB\x00"
FORMAT_VERSION: int = 1
FILE_HEADER_SIZE: int = 64

class RecordType(IntEnum):
    SCHEMA = 1; SERIES = 2; BLOCK = 3; DELETE = 4; COMMIT = 5

@dataclass(frozen=True)
class FileHeader:
    format_version: int; flags: int; created_ns: int; record_count_hint: int
    def to_dict(self) -> dict[str, object]

@dataclass(frozen=True)
class Record:
    rec_type: int; offset: int; payload: memoryview
    @property def payload_len(self) -> int

def crc32c(data: bytes | memoryview) -> int
def pack_header(*, created_ns: int, flags: int = 0, record_count_hint: int = 0,
                format_version: int = FORMAT_VERSION) -> bytes      # exactly 64 bytes
def unpack_header(buf: bytes | memoryview) -> FileHeader             # raises FormatError
def pack_record(rec_type: int, payload: bytes) -> bytes              # full framed record
def record_total_len(payload_len: int) -> int                        # 14 + payload_len
def iter_records(buf: bytes | memoryview, *, start: int = FILE_HEADER_SIZE
                 ) -> Iterator[Record]                               # stops at first bad record
def scan_records(buf: bytes | memoryview) -> tuple[list[Record], int, list[str]]
    # (valid records, bytes consumed end offset, human-readable problems)
```

`crc32c` = Castagnoli polynomial `0x1EDC6F41`, reflected, init `0xFFFFFFFF`, final xor
`0xFFFFFFFF`, table-driven, and the returned value is the standard CRC-32C of the data
(so `crc32c(b"123456789") == 0xE3069283` — test this exact value).

Payload schemas (all little-endian, all offsets stable):

```
SCHEMA payload:  u32 schema_version (=1) | u16 block_points | u16 reserved
SERIES payload:  u64 series_id | u16 name_len | u8 flags | 5 bytes reserved
                 | utf-8 name_len bytes of the canonical series name
BLOCK  payload:  u64 series_id | i64 min_ts | i64 max_ts | u32 count
                 | u32 encoded_len | encoded_len bytes (gorilla.encode_block output)
DELETE payload:  u64 series_id | i64 start_ns | i64 end_ns
                 | u64 points_marked  (end_ns == 0x7FFF... means "to infinity")
COMMIT payload:  u64 record_seq | u64 record_count | Q monotonic end offset
```

## series.py (owner: core)

Canonical identity is one string: `metric{k1="v1",k2="v2"}` with keys sorted, no spaces,
no trailing comma; a metric with no labels is just `metric`. Metric names match
`[a-zA-Z_:][a-zA-Z0-9_:]*`, label names `[a-zA-Z_][a-zA-Z0-9_]*`. Label values are
escaped with backslash for `\`, `"`, `\n`.

```python
MAX_SERIES_NAME = 4096

def format_series_name(metric: str, labels: Mapping[str, str] | None = None) -> str
def parse_series_name(name: str) -> tuple[str, dict[str, str]]      # raises SchemaError
def validate_metric_name(metric: str) -> str                        # raises SchemaError
def validate_labels(labels: Mapping[str, str]) -> dict[str, str]    # raises SchemaError
def quote_label_value(value: str) -> str
def is_valid_series_name(name: str) -> bool
```

## storage.py (owner: core)

Single append-only file. One writer holds an exclusive OS lock; any number of readers open
the file read-only (mmap) and call `refresh()` to see newly appended records.

```python
DEFAULT_BLOCK_POINTS = 1024
MAX_BLOCK_POINTS = 65536
LOCK_SUFFIX = ".granule-lock"

@dataclass
class SeriesMeta:
    name: str; metric: str; labels: dict[str, str]
    points: int; blocks: int; size_bytes: int
    min_ts: int | None; max_ts: int | None
    def to_dict(self) -> dict[str, object]

@dataclass
class StoreStats:
    path: str; format_version: int; created_ns: int; series_count: int
    block_count: int; record_count: int; points: int; size_bytes: int
    min_ts: int | None; max_ts: int | None; deleted_points: int
    lock_state: str            # "unlocked" | "writer" | "reader" | "locked"
    def to_dict(self) -> dict[str, object]

@dataclass
class VerifyReport:
    ok: bool; header_ok: bool; record_count: int; series_count: int
    block_count: int; points: int; wasted_bytes: int
    errors: list[str]; repairs: list[str]; duration_ms: float
    def to_dict(self) -> dict[str, object]

@dataclass
class CompactReport:
    before_bytes: int; after_bytes: int; series: int; blocks: int
    points: int; records_before: int; records_after: int
    duration_ms: float; output_path: str
    def to_dict(self) -> dict[str, object]

class Store:
    @classmethod
    def open(cls, path: str | os.PathLike[str], *, create: bool = True,
             readonly: bool = False, block_points: int = DEFAULT_BLOCK_POINTS,
             sync_on_write: bool = False, allow_recovery: bool = True) -> "Store"
    @property def path(self) -> pathlib.Path
    @property def closed(self) -> bool
    @property def readonly(self) -> bool

    def append(self, series: str, timestamps: Sequence[int],
               values: Sequence[float]) -> int          # returns number of points stored
    def append_many(self, batches: Iterable[tuple[str, Sequence[int], Sequence[float]]]) -> int
    def flush(self) -> None                             # write buffered points as blocks
    def sync(self) -> None                              # fsync the data file
    def close(self) -> None                             # flush + COMMIT + release lock
    def refresh(self) -> None                           # rescan tail for new records
    def read(self, series: str, *, start: int | None = None,
             end: int | None = None) -> Iterator[tuple[int, float]]
    def series(self) -> list[SeriesMeta]                # stable order: first appearance
    def stats(self) -> StoreStats
    def verify(self, *, deep: bool = True) -> VerifyReport
    def compact(self, *, target: str | os.PathLike[str] | None = None,
                drop_empty: bool = True) -> CompactReport
    def delete(self, series: str, *, start: int | None = None,
               end: int | None = None) -> int           # tombstones; returns points affected
    def __enter__(self) -> "Store"
    def __exit__(self, *exc: object) -> None
```

Semantics that tests must pin down:

1. `open(create=True)` on a missing file creates a header + SCHEMA record. `create=False`
   on a missing file raises `FormatError`; bad magic raises `FormatError`; a truncated
   header raises `FormatError`.
2. `read()` yields `(ts, value)` in ascending `ts` order for points inside `[start, end)`,
   merging blocks written out of order, and applying DELETE tombstones. Duplicate
   timestamps collapse to the **last written** value.
3. Out-of-order appends create a new block; blocks never span a rewrite. Points inside a
   single `append()` call must be strictly increasing, else `EncodingError`.
4. Crash safety: the record CRC plus `scan_records` recovery means a truncated tail record
   is dropped, the file is physically truncated to the last valid record on the next
   writable `open`, and reading a torn file never raises (it reports the loss through
   `stats()`/`verify()`). No `fsync` is required for logical consistency.
5. Locking: a second writer (`create=True`, writable) on the same path raises `LockError`
   immediately (do **not** block). Readers may open while a writer holds the lock.
   `sync_on_write=True` fsyncs after every `append()`; default is flush-on-close only.
6. `compact()` writes a fresh file (default `path + ".compact"`), atomically replaces the
   original with `os.replace`, preserves every readable point, drops tombstoned points
   when `drop_empty=True`, and leaves the store usable afterwards.
7. `verify(deep=True)` decodes every block; a corrupt block is reported, never raised.
8. `stats()["size_bytes"]` is the on-disk size; `points` counts live points.

## aggregate.py (owner: query)

Pure functions over `(ts, value)` samples; no I/O, no Store import.

```python
Sample = tuple[int, float]           # (timestamp_ns, value)

def rate(samples: Sequence[Sample]) -> float            # per-second, needs >= 2 points
def irate(samples: Sequence[Sample]) -> float           # last two points
def increase(samples: Sequence[Sample]) -> float        # rate * covered span
def delta(samples: Sequence[Sample]) -> float
def deriv(samples: Sequence[Sample]) -> float           # least-squares slope per second
def sum_over_time(samples: Sequence[Sample]) -> float
def avg_over_time(samples: Sequence[Sample]) -> float
def min_over_time(samples: Sequence[Sample]) -> float
def max_over_time(samples: Sequence[Sample]) -> float
def count_over_time(samples: Sequence[Sample]) -> float
def last_over_time(samples: Sequence[Sample]) -> float
def stddev_over_time(samples: Sequence[Sample]) -> float
def quantile_over_time(samples: Sequence[Sample], q: float) -> float
def abs_value(v: float) -> float
def sqrt_value(v: float) -> float
def clamp_min_value(v: float, lo: float) -> float
def clamp_max_value(v: float, hi: float) -> float
def extrapolated_rate(samples: Sequence[Sample], start: int, end: int) -> float
    # Prometheus-style extrapolation to the window bounds, monotonic-counter aware

FUNCTIONS: dict[str, Callable[..., float]]     # the public dispatch table above
RANGE_FUNCTIONS: frozenset[str]                # names that need a range selector
AGGREGATORS: dict[str, str]                    # "sum"|"avg"|"min"|"max"|"count"|"stddev"|"quantile"
def aggregate(name: str, values: Sequence[float], *, quantile: float | None = None) -> float
```

Edge behaviour (documented, tested): empty input → `0.0` for sums/counts, `nan` for
`min/max/avg/stddev/quantile`; a counter reset (value decreases) makes `rate` treat the
decrease as a reset and continue from the new value; `rate` over a single point → `nan`.

## query.py (owner: query)

PromQL-flavoured **subset**. Time is nanoseconds; `start`/`end` are inclusive bounds on
the evaluation grid.

```python
@dataclass(frozen=True)
class Point:
    ts: int; value: float

@dataclass
class Series:
    name: str                 # canonical series name, e.g. http_total{job="api"}
    metric: str
    labels: dict[str, str]
    points: list[Point]
    def values(self) -> list[float]
    def __len__(self) -> int

@dataclass
class QueryResult:
    expr: str; start: int; end: int; step: int | None
    series: list[Series]
    warnings: list[str]
    def to_dict(self) -> dict[str, object]      # JSON-safe nested dict
    @property def is_empty(self) -> bool

class VectorSelector:      # parsed selector
    metric: str | None; matchers: list[Match]; range_ns: int | None
    def matches(self, series_name: str) -> bool

class Match:
    label: str; op: str        # "=", "!=", "=~", "!~"
    value: str

class Query:
    def __init__(self, store: Store, *, max_series: int = 100_000) -> None
    def parse(self, expr: str) -> ParsedExpr
    def select(self, selector: str, *, start: int | None = None, end: int | None = None,
               limit: int | None = None) -> list[Series]
    def query(self, expr: str, *, start: int, end: int,
              step: int | None = None, limit: int | None = None) -> QueryResult
    def instant(self, expr: str, *, at: int | None = None,
                lookback: int = 300_000_000_000) -> QueryResult
```

Supported grammar (whitespace-insensitive, case-sensitive keywords):

```
expr      := agg_expr | func_expr | selector
selector  := metric ( "{" matcher ("," matcher)* "}" )? ( "[" duration "]" )?
matcher   := label ("=" | "!=" | "=~" | "!~") string
agg_expr  := aggname ( "(" expr ")" | "(" expr "," number ")" ) ( "by" | "without" ) "(" labels ")"
func_expr := funcname "(" ( selector | number | nothing ) ")"      # e.g. abs(x), sqrt(x)
number    := float, duration := (number)(ms|s|m|h|d|w)
```

`sum by (x) (rate(...))` must parse; `rate(x[5m]) by (y)` is **not** valid PromQL and must
raise `QueryError`. Aggregations: `sum avg min max count stddev stddev_pop quantile`,
plus `topk`/`bottomk` (by value, per step, `k` as the second arg). Functions: every name
in `aggregate.FUNCTIONS`, applied element-wise to the *range* when the argument is a range
selector, or to the single value when it is an instant selector.

Semantics: `query()` evaluates the expression on the grid
`start, start+step, ..., <= end`. `step=None` → `(end - start) // 500` clamped to at least
1 second. `sum_over_time(x[5m])` at grid point `t` uses the half-open window
`(t - 5m, t]`. Selectors without a range are instant validators: the value at `t` is the
last sample inside `(t - lookback, t]`. Wildcard-only selectors (`{job="api"}`) are
allowed and match by labels alone. `limit` caps the number of output series.

`QueryResult.to_dict()` shape:

```python
{"expr": str, "start": int, "end": int, "step": int | None, "warnings": [str],
 "series": [{"name": str, "metric": str, "labels": {str: str},
             "points": [{"ts": int, "value": float}]}]}
```

## term/colors.py (owner: term)

```python
def supports_color(stream: object | None = None) -> bool
    # honours NO_COLOR (any value, per no-color.org), GRANULE_FORCE_COLOR, isatty()
def paint(text: str, *, fg: str | None = None, bg: str | None = None,
          bold: bool = False, dim: bool = False, italic: bool = False,
          underline: bool = False) -> str            # returns text unchanged when disabled
def strip_ansi(text: str) -> str
def visible_width(text: str) -> int                  # CJK/wide chars count 2 (unicodedata)
def human_bytes(n: float) -> str                     # "1.5 MiB"
def human_duration(ns: float) -> str                 # "1.5h", "250ms", "3d"
def human_si(n: float) -> str                        # "1.2k", "3.4M"
def fmt_value(v: float) -> str                       # "nan" | "1.234" | "1.2e+09" style
def color_ramp(values: Sequence[float], *, scheme: str = "viridis") -> list[str]
    # scheme in {"viridis", "plasma", "cool", "heat"}; length == len(values), "#rrggbb"
PALETTE: tuple[str, ...]                             # >= 8 distinct ANSI-256-ish hex colours
```

## term/charts.py (owner: term)

All functions are **pure string producers** — no printing, no tty inspection.

```python
def sparkline(values: Sequence[float], *, width: int | None = None,
              empty: str = " ") -> str             # one line, no trailing newline
def braille_plot(xs: Sequence[float], ys: Sequence[float], *, width: int = 72,
                 height: int = 16, style: str = "line",    # "line"|"area"|"dots"|"bars"
                 y_range: tuple[float, float] | None = None, y_label: bool = True,
                 x_label: bool = True) -> str
def histogram(values: Sequence[float], *, bins: int = 20, width: int = 40,
              char: str = "█") -> str
def heatmap(rows: Sequence[Sequence[float]], *, cell_width: int = 2,
            ramp: str = "viridis", missing: str = " ") -> str
def bar_chart(labels: Sequence[str], values: Sequence[float], *,
              width: int = 40, char: str = "█") -> str
def axis_labels(low: float, high: float, *, width: int = 12) -> str
    # "1.0k" right-aligned column prefixes for braille_plot's left gutter
```

`braille_plot` returns exactly `height` lines joined with `"\n"` (no trailing newline).
Braille dots are Unicode `U+2800` + bit pattern; X resolution is `2 * width`,
Y resolution `4 * height`. `style="line"` connects successive samples; `"area"` fills
downward; `"dots"` plots isolated points; `"bars"` draws one column per x bucket.
Non-finite values are skipped. All output widths are measured in display cells.

## term/table.py (owner: term)

```python
def render_table(headers: Sequence[str], rows: Sequence[Sequence[object]], *,
                 align: Sequence[str] | None = None,      # "left"|"right"|"center" per column
                 max_width: int | None = None,            # total terminal budget
                 border: str = "unicode",                 # "unicode"|"ascii"|"none"
                 max_rows: int | None = None,
                 footer: str | None = None,
                 color: bool = False) -> str
```
Escaped cells (`escape_cell`) may be supplied with ANSI already applied when
`color=True`; column width is computed with `visible_width`, never `len`. Truncation uses
an ellipsis `…` and per-column proportional shrinking. `border="none"` emits a header
underline made of `─` instead of a full grid. Returns text without a trailing newline.

## term/__init__.py (owner: term)

Re-exports `sparkline, braille_plot, histogram, heatmap, bar_chart, render_table,
paint, supports_color, strip_ansi, visible_width, human_bytes, human_duration, human_si,
fmt_value, color_ramp, PALETTE`. Must import lazily-safe on Windows (no `curses` import).

## parse.py (owner: cli)

```python
def parse_time(text: str, *, now: int | None = None, default_unit: str = "ns") -> int
    # "1700000000" -> magnitude heuristic (s/ms/us/ns), RFC3339 ("2024-01-02T03:04:05Z",
    # with fractional seconds and offsets), "now", "now-1h", "-90m", "+2d", "2024-01-02"
def parse_duration(text: str) -> int                     # "5m", "1h30m", "250ms", "2w"
def parse_value(text: str) -> float
def parse_label(text: str) -> tuple[str, str]            # "k=v"
def parse_labels(items: Sequence[str]) -> dict[str, str]
def parse_matchers(text: str) -> list[tuple[str, str, str]]
def format_time(ns: int, *, fmt: str = "iso") -> str     # "iso"|"unix"|"unix_ms"|"rel"
def parse_size(text: str) -> int                         # "10MiB", "512k"
```
`parse_time` raises `TimeParseError` on garbage; it never silently returns 0. `now` is
injectable so tests are deterministic.

## cli.py (owner: cli)

Entry point `granule` (declared in `pyproject.toml` as `granuledb.cli:main`).
`def main(argv: Sequence[str] | None = None) -> int` — returns a process exit code and
never calls `sys.exit` itself (except in the `__main__` guard).

Exit codes: `0` success, `1` usage error (`argparse` errors map here), `2` runtime/store
error, `3` corrupt data found by `verify`.

Commands (see `docs/CLI.md`, which this module's owner writes):

| command | required behaviour |
|---|---|
| `init PATH` | create an empty store, print its path and byte size |
| `write PATH --series NAME [--label k=v]... (--point TS=VALUE)...` | append one point set |
| `write PATH --stdin` | read JSON Lines `{"series":..,"labels":{..},"ts":..,"value":..}` |
| `import PATH FILE` | CSV with `--ts-col --value-col --series-col --label-cols` |
| `query PATH EXPR [-s START] [-e END] [--step DUR] [--format table\|json\|csv\|chart\|sparkline] [--limit N]` | evaluate and render |
| `series PATH [--match SUBSTR] [--format table\|json]` | list series metadata |
| `stats PATH [--json]` | one-screen summary with human bytes |
| `verify PATH [--json]` | deep verification, exit 3 when broken |
| `compact PATH [--target PATH]` | rewrite, print before/after |
| `chart PATH EXPR [--width W] [--height H] [--style line\|area\|dots\|bars]` | braille plot |
| `tail PATH EXPR [--interval 1s] [--count N]` | poll + print new samples (Ctrl-C exits cleanly) |
| `tui PATH [--expr EXPR]` | `granuledb.tui.run(...)`, degrade gracefully without a tty |
| `version` | package version and format version |

Defaults: `--start` `now-1h`, `--end` `now`; `--format` is `table` when stdout is a tty
and `json` otherwise. Human-readable numbers come from `term`, and error messages go to
stderr as `granule: <message>`.

## tui.py (owner: tui)

```python
def run(path: str | os.PathLike[str], *, expr: str | None = None,
        refresh_s: float = 1.0) -> int
```
`curses` dashboard: header (store path, size, series, points), a braille plot of the
chosen expression, a live sparkline strip, and a scrolling series table. Keys: `q` quit,
`r` re-read, `+`/`-` zoom the window, `1..5` presets. Must raise `GranuleError` (handled by
`cli`) when `curses` is unavailable, and must restore the terminal in `finally`.

## serve.py (owner: lead)

```python
def serve(store_path: str | os.PathLike[str], *, host: str = "127.0.0.1",
          port: int = 8428, readonly: bool = True) -> None
```
Routes: `GET /healthz`, `GET /api/v1/series`, `GET /api/v1/query?query=&time=` (instant),
`GET /api/v1/query_range?query=&start=&end=&step=`, `GET /metrics` (Prometheus text
exposition: `# TYPE <metric> gauge` + one line per series with its label set),
`GET /` (small HTML page). Errors are JSON `{"status":"error","error":str}` with 400/404/500.

## `__init__.py` (owner: lead)

```python
__version__ = "0.1.0"
```
and re-exports `Store, SeriesMeta, StoreStats, VerifyReport, CompactReport, Query,
QueryResult, Series, Point, Match, VectorSelector`, every exception, and `__all__`.

---

## Test matrix (each owner writes their own file)

* `tests/test_gorilla.py` — 10k random walks round-trip; constant series compresses to
  `< 0.2 bits/point`; monotonic ms/ns spacing; huge deltas; single point; NaN/inf rejected;
  `decode_block` on truncated/garbage bytes raises `CorruptionError`.
* `tests/test_format.py` — exact 64-byte header; CRC-32C reference value; record round-trip;
  `scan_records` stops at a corrupt record and reports it; length bounds.
* `tests/test_series.py` — canonical formatting, escaping round-trip, invalid names.
* `tests/test_storage.py` — append/read round-trip, out-of-order merge, duplicate
  last-wins, range half-open, delete tombstones, stats, series metadata, compaction
  equivalence, `verify` clean, `LockError` for a second writer, reader sees appends after
  `refresh()`, reopen after close.
* `tests/test_recovery.py` — for every prefix `k` of the file (sampled): truncating to `k`
  never raises on open/read; the last intact points survive; `verify` flags `ok=False`
  only when bytes were actually lost.
* `tests/test_aggregate.py` — counter resets, single point, empty input, quantiles,
  extrapolation bounds, stddev.
* `tests/test_query.py` — selector matching (`=`, `!=`, `=~`, `!~`, wildcard), grid
  alignment, `rate` windows, `sum by`, `topk`, `parse` errors, `to_dict` JSON shape.
* `tests/test_term.py` — sparkline width/clipping, braille line count and dot bits,
  histogram monotonicity, table alignment with CJK, ANSI stripping, `NO_COLOR`.
* `tests/test_parse.py` — heuristics, RFC3339 with offsets, relative forms, durations.
* `tests/test_cli.py` — `main([...])` end-to-end against `tmp_path` (init/write/query/
  series/stats/verify/compact), exit codes, JSON shape, `--format csv`.
* `tests/test_serve.py` (lead) — start on port 0 in a thread, hit every route.

Coverage target: **>= 85% of `src/granuledb`**, with `storage.py` and `gorilla.py` >= 90%.
