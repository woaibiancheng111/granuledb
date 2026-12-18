"""``granule`` -- the command line front end for GranuleDB.

``main(argv=None) -> int`` returns a process exit code and never calls ``sys.exit``
itself.  Exit codes are:

===  ==========================================================================
0    success
1    usage error (bad flags, unknown command, missing required argument)
2    runtime error (store problem, parse problem, query problem)
3    ``verify`` found corrupt data
===  ==========================================================================

Every user-facing failure is written to stderr as ``granule: <message>``.  Human output
goes through the :mod:`granuledb.term` helpers, so colour appears only when the stream
supports it and ``NO_COLOR``/``GRANULE_FORCE_COLOR`` are honoured.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
from typing import Any, Iterable, NoReturn, Sequence

from . import __format_version__, __version__
from .errors import GranuleError, QueryError
from .parse import (
    format_time,
    parse_duration,
    parse_labels,
    parse_time,
    parse_value,
)
from .query import Query, QueryResult
from .series import format_series_name
from .storage import Store
from .term import (
    braille_plot,
    fmt_value,
    human_bytes,
    human_duration,
    human_si,
    paint,
    render_table,
    sparkline,
    supports_color,
)

PROG = "granule"

__all__ = ["build_parser", "main"]

#: default lookback used by ``--start`` and by ``tail``'s first poll.
DEFAULT_RANGE = "1h"

#: maximum points handed to ``Store.append`` in one call when importing.
_IMPORT_CHUNK = 8192

_TS_HEADERS = {"ts", "t", "time", "timestamp", "_time", "date", "datetime"}
_VALUE_HEADERS = {"value", "v", "val", "_value", "y", "sample"}
_SERIES_HEADERS = {"series", "name", "metric", "series_name", "__name__", "metric_name"}

_FORMATS = ("table", "json", "csv", "chart", "sparkline")


# --------------------------------------------------------------------------------------
# argparse plumbing -- errors become return codes instead of SystemExit
# --------------------------------------------------------------------------------------


class _ParserExit(Exception):
    """Internal signal used to unwind out of :mod:`argparse` without ``sys.exit``."""

    def __init__(self, status: int, message: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _Parser(argparse.ArgumentParser):
    """An ``ArgumentParser`` that raises instead of exiting the interpreter."""

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        raise _ParserExit(status, message)

    def error(self, message: str) -> NoReturn:
        usage = self.format_usage().rstrip("\n")
        raise _ParserExit(1, f"{usage}\n{self.prog}: error: {message}")


def _common_options(*, suppress_defaults: bool = False) -> _Parser:
    """Flags accepted before and after the sub-command.

    Sub-parsers get ``SUPPRESS`` defaults so a value already set on the parent parser
    (``granule --no-color stats ...``) is not silently reset to ``None`` when the
    sub-parser runs.
    """
    default: Any = argparse.SUPPRESS if suppress_defaults else None
    parser = _Parser(add_help=False)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--color",
        dest="color",
        action="store_true",
        default=default,
        help="force ANSI colour even when stdout is not a terminal",
    )
    group.add_argument(
        "--no-color",
        dest="color",
        action="store_false",
        default=default,
        help="disable ANSI colour (also honours NO_COLOR)",
    )
    return parser


def _add_time_args(parser: _Parser) -> None:
    parser.add_argument(
        "-s",
        "--start",
        default=f"now-{DEFAULT_RANGE}",
        metavar="TIME",
        help=f"range start, inclusive (default: now-{DEFAULT_RANGE})",
    )
    parser.add_argument(
        "-e",
        "--end",
        default="now",
        metavar="TIME",
        help="range end, inclusive (default: now)",
    )
    parser.add_argument(
        "--step",
        default=None,
        metavar="DUR",
        help="evaluation step, e.g. 15s (default: derived from the range)",
    )


def build_parser() -> _Parser:
    """Construct the full argument tree (also handy for ``--help`` in tests)."""
    common = _common_options()
    sub_common = _common_options(suppress_defaults=True)
    parser = _Parser(
        prog=PROG,
        parents=[common],
        description="GranuleDB -- a single-file embedded time-series store.",
        epilog="Run 'granule <command> --help' for per-command options.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROG} {__version__} (format {__format_version__}, "
        f"python {sys.version.split()[0]})",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    # -- init ---------------------------------------------------------------------
    p = subparsers.add_parser("init", parents=[sub_common], help="create an empty store")
    p.add_argument("path", metavar="PATH", help="store file to create")
    p.set_defaults(func=cmd_init)

    # -- write --------------------------------------------------------------------
    p = subparsers.add_parser("write", parents=[sub_common], help="append points")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--series", metavar="NAME", help="metric name, labels folded in via --label")
    p.add_argument("--label", action="append", default=[], metavar="K=V", help="label, repeatable")
    p.add_argument(
        "--point",
        action="append",
        default=[],
        metavar="TS=VALUE",
        help="point to append, repeatable; TS accepts any timestamp literal",
    )
    p.add_argument(
        "--stdin",
        action="store_true",
        help="read JSON Lines from stdin instead of --series/--point",
    )
    p.set_defaults(func=cmd_write)

    # -- import -------------------------------------------------------------------
    p = subparsers.add_parser("import", parents=[sub_common], help="import a CSV file")
    p.add_argument("path", metavar="PATH", help="store file")
    p.add_argument("file", metavar="FILE", help="CSV file ('-' reads stdin)")
    p.add_argument("--ts-col", default=None, metavar="COL", help="timestamp column (name or index)")
    p.add_argument("--value-col", default=None, metavar="COL", help="value column (name or index)")
    p.add_argument(
        "--series-col", default=None, metavar="COL", help="series column (name or index)"
    )
    p.add_argument(
        "--label-cols",
        default=None,
        metavar="COLS",
        help="comma-separated columns turned into labels",
    )
    p.add_argument("--series", default=None, metavar="NAME", help="constant series name")
    p.add_argument(
        "--label", action="append", default=[], metavar="K=V", help="constant label, repeatable"
    )
    p.add_argument("--delimiter", default=None, metavar="CHAR", help="force a CSV delimiter")
    p.add_argument("--no-header", action="store_true", help="treat the first row as data")
    p.set_defaults(func=cmd_import)

    # -- query --------------------------------------------------------------------
    p = subparsers.add_parser("query", parents=[sub_common], help="evaluate an expression")
    p.add_argument("path", metavar="PATH")
    p.add_argument("expr", metavar="EXPR")
    _add_time_args(p)
    p.add_argument("--format", default=None, choices=_FORMATS, help="output format")
    p.add_argument("--json", action="store_true", help="shorthand for '--format json'")
    p.add_argument("--limit", type=int, default=None, metavar="N", help="cap the series count")
    p.set_defaults(func=cmd_query)

    # -- series -------------------------------------------------------------------
    p = subparsers.add_parser("series", parents=[sub_common], help="list series")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--match", default=None, metavar="SUBSTR", help="substring filter on the name")
    p.add_argument("--format", default=None, choices=("table", "json"), help="output format")
    p.add_argument("--json", action="store_true", help="shorthand for '--format json'")
    p.add_argument("--limit", type=int, default=None, metavar="N")
    p.set_defaults(func=cmd_series)

    # -- stats --------------------------------------------------------------------
    p = subparsers.add_parser("stats", parents=[sub_common], help="store summary")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_stats)

    # -- verify -------------------------------------------------------------------
    p = subparsers.add_parser("verify", parents=[sub_common], help="deep integrity check")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--shallow", action="store_true", help="skip block decoding")
    p.set_defaults(func=cmd_verify)

    # -- compact ------------------------------------------------------------------
    p = subparsers.add_parser("compact", parents=[sub_common], help="rewrite the store")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--target", default=None, metavar="PATH", help="write here instead of replacing")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_compact)

    # -- chart --------------------------------------------------------------------
    p = subparsers.add_parser("chart", parents=[sub_common], help="braille plot of an expression")
    p.add_argument("path", metavar="PATH")
    p.add_argument("expr", metavar="EXPR")
    _add_time_args(p)
    p.add_argument("--width", type=int, default=72, metavar="W")
    p.add_argument("--height", type=int, default=16, metavar="H")
    p.add_argument("--style", default="line", choices=("line", "area", "dots", "bars"))
    p.add_argument("--limit", type=int, default=None, metavar="N")
    p.set_defaults(func=cmd_chart)

    # -- tail ---------------------------------------------------------------------
    p = subparsers.add_parser("tail", parents=[sub_common], help="poll and print new samples")
    p.add_argument("path", metavar="PATH")
    p.add_argument("expr", metavar="EXPR")
    p.add_argument("--interval", default="1s", metavar="DUR", help="poll interval (default 1s)")
    p.add_argument("--count", type=int, default=None, metavar="N", help="stop after N polls")
    p.set_defaults(func=cmd_tail)

    # -- tui ----------------------------------------------------------------------
    p = subparsers.add_parser("tui", parents=[sub_common], help="live dashboard")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--expr", default=None, metavar="EXPR", help="expression to plot")
    p.set_defaults(func=cmd_tui)

    # -- version ------------------------------------------------------------------
    p = subparsers.add_parser("version", parents=[sub_common], help="print versions")
    p.set_defaults(func=cmd_version)

    return parser


# --------------------------------------------------------------------------------------
# output helpers
# --------------------------------------------------------------------------------------


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _err(message: str) -> None:
    sys.stderr.write(f"{PROG}: {message}\n")


def _jsonify(value: Any) -> Any:
    """Make a payload strictly JSON-safe: non-finite floats become their Prometheus names."""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "+Inf" if value > 0 else "-Inf"
        return value
    if isinstance(value, dict):
        return {str(key): _jsonify(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonify(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _dump_json(payload: Any) -> None:
    sys.stdout.write(json.dumps(_jsonify(payload), ensure_ascii=False) + "\n")


def _terminal_width() -> int | None:
    raw = os.environ.get("COLUMNS", "")
    if raw.isdigit():
        width = int(raw)
        if width >= 20:
            return width
    return None


def _table(
    args: argparse.Namespace,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    align: Sequence[str],
) -> str:
    return render_table(
        headers,
        rows,
        align=align,
        max_width=_terminal_width(),
        border="unicode",
        color=supports_color(sys.stdout),
    )


def _pick_format(args: argparse.Namespace, default: str = "table") -> str:
    """Resolve the output format.

    Precedence, highest first: an explicit ``--json`` flag, then ``--format``,
    then the default (table on a terminal, json for a pipe). ``--json`` wins
    over ``--format`` on purpose: a flag that can be silently out-voted is how
    a script ends up parsing CSV that it asked to be JSON.
    """
    if args.__dict__.get("json"):
        return "json"
    chosen: object = getattr(args, "format", None)
    if chosen is not None:
        if not isinstance(chosen, str):
            raise QueryError(f"invalid output format {chosen!r}")
        if chosen:
            return chosen
    return default if sys.stdout.isatty() else "json"


# --------------------------------------------------------------------------------------
# store / time helpers
# --------------------------------------------------------------------------------------


def _open_read(path: str) -> Store:
    return Store.open(path, create=False, readonly=True)


def _open_write(path: str) -> Store:
    return Store.open(path, create=False)


def _copy_file(source: str, destination: str, *, chunk: int = 1 << 20) -> None:
    """Copy ``source`` to ``destination`` byte for byte (no ``shutil`` dependency)."""
    with open(source, "rb") as rfh, open(destination, "wb") as wfh:
        while True:
            block = rfh.read(chunk)
            if not block:
                break
            wfh.write(block)


def _resolve_range(args: argparse.Namespace) -> tuple[int, int, int | None]:
    """Return ``(start, end, step_ns)`` with both bounds resolved against one ``now``."""
    now = time.time_ns()
    start = parse_time(args.start, now=now)
    end = parse_time(args.end, now=now)
    if end < start:
        raise QueryError("range end is before its start")
    step = parse_duration(args.step) if args.step else None
    return start, end, step


def _split_pair(text: str, what: str) -> tuple[str, str]:
    """Split ``LEFT=RIGHT`` on the last ``=`` (so ``TS=-5`` keeps its sign)."""
    if "=" not in text:
        raise QueryError(f"invalid {what} {text!r} (expected LEFT=RIGHT)")
    left, _, right = text.rpartition("=")
    if not left or not right:
        raise QueryError(f"invalid {what} {text!r} (expected LEFT=RIGHT)")
    return left, right


def _canonical(series: str, labels: dict[str, str]) -> str:
    """Fold labels into a canonical name; a pre-formatted name passes through."""
    if not labels:
        return series
    if "{" in series:
        return series
    return format_series_name(series, labels)


# --------------------------------------------------------------------------------------
# commands -- lifecycle
# --------------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    """Create (or open) an empty store and report its byte size."""
    path = os.fspath(args.path)
    existed = os.path.exists(path)
    store = Store.open(path, create=True)
    store.close()
    size = os.path.getsize(path)
    verb = "opened" if existed else "created"
    _out(f"{paint(verb, bold=True)} {path} ({human_bytes(size)})")
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    """Print the package, on-disk format and interpreter versions."""
    del args
    _out(f"{PROG} {__version__} (format {__format_version__}, python {sys.version.split()[0]})")
    return 0


# --------------------------------------------------------------------------------------
# commands -- ingest
# --------------------------------------------------------------------------------------


def _collect_points(items: Sequence[str]) -> tuple[list[int], list[float]]:
    """Parse ``TS=VALUE`` pairs, sorting and collapsing duplicate timestamps (last wins)."""
    merged: dict[int, float] = {}
    for item in items:
        ts_text, value_text = _split_pair(item, "point")
        merged[parse_time(ts_text)] = parse_value(value_text)
    ordered = sorted(merged.items())
    return [ts for ts, _ in ordered], [value for _, value in ordered]


def _write_json_lines(stream: Iterable[str], path: str) -> int:
    """Append the JSON Lines stream (``{"batch": [...]}`` allowed anywhere)."""
    groups: dict[str, dict[int, float]] = {}
    rejected = 0
    accepted = 0
    for lineno, raw in enumerate(stream, 1):
        line = raw.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            _err(f"line {lineno}: invalid JSON ({exc.msg})")
            rejected += 1
            continue
        records = payload.get("batch") if isinstance(payload, dict) else None
        if records is not None:
            if not isinstance(records, list):
                _err(f"line {lineno}: 'batch' must be a list")
                rejected += 1
                continue
            candidates = records
        else:
            candidates = [payload]
        for record in candidates:
            try:
                name, timestamps, values = _record_to_points(record, lineno)
            except (GranuleError, ValueError) as exc:
                _err(f"line {lineno}: {exc}")
                rejected += 1
                continue
            bucket = groups.setdefault(name, {})
            for ts, value in zip(timestamps, values):
                bucket[ts] = value
            accepted += 1

    if not groups:
        _err(f"nothing to write ({rejected} row(s) rejected)")
        return 2

    batches = [(_name, *_lists(bucket)) for _name, bucket in groups.items()]
    with _open_write(path) as store:
        written = store.append_many(batches)
    _out(f"wrote {paint(human_si(written), fg='green')} points to {human_si(len(groups))} series")
    if rejected:
        _err(f"{rejected} row(s) rejected, {accepted} accepted")
    return 0


def _lists(bucket: dict[int, float]) -> tuple[list[int], list[float]]:
    ordered = sorted(bucket.items())
    return [ts for ts, _ in ordered], [value for _, value in ordered]


def _record_to_points(record: object, lineno: int) -> tuple[str, list[int], list[float]]:
    """Validate one JSON Lines record into ``(series, [ts], [value])``."""
    if not isinstance(record, dict):
        raise ValueError("expected a JSON object")
    series = record.get("series")
    if not isinstance(series, str) or not series:
        raise ValueError("missing or empty 'series'")
    labels = record.get("labels")
    if labels is None:
        labels = {}
    if not isinstance(labels, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in labels.items()
    ):
        raise ValueError("'labels' must be an object of strings")
    if "ts" not in record:
        raise ValueError("missing 'ts'")
    if "value" not in record:
        raise ValueError("missing 'value'")
    ts_raw = record["ts"]
    if isinstance(ts_raw, bool) or not isinstance(ts_raw, (int, str)):
        raise ValueError("'ts' must be an integer or a timestamp string")
    ts = parse_time(str(ts_raw)) if isinstance(ts_raw, str) else parse_time(str(int(ts_raw)))
    value_raw = record["value"]
    if isinstance(value_raw, bool) or not isinstance(value_raw, (int, float, str)):
        raise ValueError("'value' must be a number")
    value = parse_value(str(value_raw)) if isinstance(value_raw, str) else float(value_raw)
    return _canonical(series, dict(labels)), [ts], [value]


def cmd_write(args: argparse.Namespace) -> int:
    """Append a single point set or a JSON Lines stream."""
    path = os.fspath(args.path)
    if args.stdin:
        for flag in ("series", "point"):
            if getattr(args, flag):
                raise QueryError(f"--stdin cannot be combined with --{flag}")
        if args.label:
            raise QueryError("--stdin cannot be combined with --label")
        return _write_json_lines(sys.stdin, path)

    if not args.series:
        raise QueryError("write needs --series NAME (or --stdin)")
    if not args.point:
        raise QueryError("write needs at least one --point TS=VALUE (or --stdin)")
    name = format_series_name(args.series, parse_labels(args.label))
    timestamps, values = _collect_points(args.point)
    with _open_write(path) as store:
        written = store.append(name, timestamps, values)
    _out(f"wrote {paint(human_si(written), fg='green')} points to {name}")
    return 0


def _csv_dialect(delimiter: str) -> type[csv.Dialect]:
    """Build a dialect for an explicit delimiter instead of mutating ``csv.excel``."""
    if len(delimiter) != 1:
        raise QueryError(f"delimiter must be one character, got {delimiter!r}")

    class _Fixed(csv.excel):
        """``csv.excel`` with the requested delimiter."""

    _Fixed.delimiter = delimiter
    return _Fixed


def _split_rows(text: str, delimiter: str | None) -> tuple[list[list[str]], str]:
    """Split CSV text into rows, sniffing the delimiter unless one was forced."""
    if delimiter:
        dialect = _csv_dialect(delimiter)
        return list(csv.reader(io.StringIO(text), dialect)), delimiter
    sample = text[:4096]
    try:
        sniffed: type[csv.Dialect] = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        sniffed = csv.excel
    chosen = getattr(sniffed, "delimiter", ",")
    return list(csv.reader(io.StringIO(text), sniffed)), chosen


def _headerish(row: Sequence[str]) -> bool:
    names = {cell.strip().lower() for cell in row}
    if names & (_TS_HEADERS | _VALUE_HEADERS | _SERIES_HEADERS):
        return True
    first = row[0].strip() if row else ""
    if not first:
        return False
    try:
        parse_time(first, now=0)
    except GranuleError:
        return True
    return False


def _resolve_column(spec: str | None, headers: Sequence[str], default: int | None) -> int | None:
    """Turn a ``--ts-col`` style spec (name or index) into a column index."""
    if spec is None:
        if default is None or default < 0 or default >= len(headers):
            return None
        return default
    text = str(spec).strip()
    if text.isdigit():
        index = int(text)
        if index >= len(headers):
            raise QueryError(f"column index {index} is out of range")
        return index
    lowered = [cell.strip().lower() for cell in headers]
    if text.lower() in lowered:
        return lowered.index(text.lower())
    raise QueryError(f"column {text!r} not found in the header")


def cmd_import(args: argparse.Namespace) -> int:
    """Import a CSV file, reporting imported and rejected rows."""
    path = os.fspath(args.path)
    source = os.fspath(args.file)
    if source == "-":
        text = sys.stdin.read()
    else:
        with open(source, "r", encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    rows, _delimiter = _split_rows(text, args.delimiter)
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        _err(f"{source}: no rows found")
        return 2

    has_header = False if args.no_header else _headerish(rows[0])
    headers = [cell.strip() for cell in rows[0]] if has_header else []
    body = rows[1:] if has_header else rows

    if has_header:
        ts_col = _resolve_column(args.ts_col, headers, 0)
        value_col = _resolve_column(args.value_col, headers, 1)
        series_col = _resolve_column(args.series_col, headers, None if args.series else 2)
        if series_col is not None and args.series is not None:
            raise QueryError("--series conflicts with an auto-detected series column")
    else:
        width = max(len(row) for row in body) if body else 0
        ts_col = _resolve_column(args.ts_col, [""] * width, 0)
        value_col = _resolve_column(args.value_col, [""] * width, 1)
        series_col = _resolve_column(args.series_col, [""] * width, None if args.series else 2)

    label_cols: list[tuple[int, str]] = []
    if args.label_cols:
        for spec in args.label_cols.split(","):
            spec = spec.strip()
            if not spec:
                continue
            column: int | None
            if has_header:
                lowered = [cell.strip().lower() for cell in headers]
                if spec.lower() not in lowered:
                    raise QueryError(f"label column {spec!r} not found in the header")
                column = lowered.index(spec.lower())
                label_name = headers[column]
            else:
                column = int(spec) if spec.isdigit() else None
                if column is None:
                    raise QueryError(f"label column {spec!r} needs a header or an index")
                label_name = f"label{column}"
            label_cols.append((column, label_name))

    constant_labels = parse_labels(args.label)
    fallback_series = args.series
    if fallback_series is None and series_col is None:
        stem = os.path.splitext(os.path.basename(source))[0] or "imported"
        fallback_series = re.sub(r"[^0-9a-zA-Z_:]", "_", stem)
        if not fallback_series or not re.match(r"[a-zA-Z_:]", fallback_series):
            fallback_series = "imported"

    groups: dict[str, dict[int, float]] = {}
    imported = 0
    rejected = 0
    for offset, row in enumerate(body, 1):
        lineno = offset + (1 if has_header else 0)
        try:
            if ts_col is None or value_col is None:
                raise QueryError("timestamp/value column missing")
            if ts_col >= len(row) or value_col >= len(row):
                raise QueryError("row is shorter than the selected columns")
            ts = parse_time(row[ts_col].strip())
            value = parse_value(row[value_col].strip())
            raw_series = ""
            if series_col is not None:
                if series_col >= len(row):
                    raise QueryError("row is shorter than the series column")
                raw_series = row[series_col].strip()
            if not raw_series:
                if not fallback_series:
                    raise QueryError("no series name for this row")
                raw_series = fallback_series
            labels = dict(constant_labels)
            for index, label_name in label_cols:
                if index < len(row):
                    labels[label_name] = row[index].strip()
            name = _canonical(raw_series, labels)
        except GranuleError as exc:
            if rejected < 5:
                _err(f"line {lineno}: {exc}")
            rejected += 1
            continue
        groups.setdefault(name, {})[ts] = value
        imported += 1

    if not groups:
        _err(f"nothing imported from {source} ({rejected} row(s) rejected)")
        return 2

    batches: list[tuple[str, list[int], list[float]]] = []
    for name, bucket in groups.items():
        ordered = sorted(bucket.items())
        timestamps = [ts for ts, _ in ordered]
        values = [value for _, value in ordered]
        for index in range(0, len(timestamps), _IMPORT_CHUNK):
            batches.append(
                (
                    name,
                    timestamps[index : index + _IMPORT_CHUNK],
                    values[index : index + _IMPORT_CHUNK],
                )
            )
    with _open_write(path) as store:
        written = store.append_many(batches)
    _out(
        f"imported {paint(human_si(imported), fg='green')} rows "
        f"({human_si(written)} points, {human_si(len(groups))} series)"
    )
    if rejected:
        _err(f"{rejected} row(s) rejected")
    return 0


# --------------------------------------------------------------------------------------
# commands -- read
# --------------------------------------------------------------------------------------


def _render_result(result: QueryResult, fmt: str, args: argparse.Namespace) -> int:
    if fmt == "json":
        _dump_json(result.to_dict())
        return 0
    if fmt == "csv":
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(["series", "ts", "value"])
        for series in result.series:
            for point in series.points:
                writer.writerow([series.name, point.ts, fmt_value(point.value)])
        return 0
    if fmt in ("chart", "sparkline"):
        if result.is_empty:
            _out(paint("(no data)", dim=True))
            return 0
        if fmt == "chart":
            _render_plot(result.series[0], result, args)
        else:
            for series in result.series:
                line = sparkline(series.values(), width=60)
                _out(f"{paint(series.name, bold=True)}  {line}")
        return 0

    if result.is_empty:
        _out(paint(f"no data for {result.expr} in range", dim=True))
        return 0
    rows: list[list[object]] = []
    for series in result.series:
        points = series.points
        if points:
            lowest = min(point.ts for point in points)
            highest = max(point.ts for point in points)
            last = points[-1].value
        else:  # pragma: no cover - a series with no points is filtered out upstream
            lowest = highest = 0
            last = float("nan")
        rows.append(
            [
                series.name,
                fmt_value(last),
                human_si(len(points)),
                format_time(lowest),
                format_time(highest),
            ]
        )
    _out(
        _table(
            args,
            ["SERIES", "LAST", "POINTS", "MIN TS", "MAX TS"],
            rows,
            ["left", "right", "right", "left", "left"],
        )
    )
    if result.warnings:
        for warning in result.warnings:
            _err(f"warning: {warning}")
    return 0


def _render_plot(series: Any, result: QueryResult, args: argparse.Namespace) -> None:
    width = max(8, min(int(getattr(args, "width", 72) or 72), 400))
    height = max(3, min(int(getattr(args, "height", 16) or 16), 100))
    style = getattr(args, "style", "line") or "line"
    points = series.points
    xs = [float(index) for index in range(len(points))]
    ys = [point.value for point in points]
    _out(paint(series.name, bold=True))
    _out(braille_plot(xs, ys, width=width, height=height, style=style, y_label=True, x_label=True))
    if len(result.series) > 1:
        _out(paint(f"({len(result.series) - 1} more series not shown)", dim=True))


def cmd_query(args: argparse.Namespace) -> int:
    """Evaluate an expression and render it."""
    path = os.fspath(args.path)
    start, end, step = _resolve_range(args)
    fmt = _pick_format(args)
    with _open_read(path) as store:
        result = Query(store).query(args.expr, start=start, end=end, step=step, limit=args.limit)
    return _render_result(result, fmt, args)


def cmd_series(args: argparse.Namespace) -> int:
    """List series metadata, optionally filtered by a name substring."""
    path = os.fspath(args.path)
    fmt = _pick_format(args)
    with _open_read(path) as store:
        metas = store.series()
    if args.match:
        needle = args.match.lower()
        metas = [meta for meta in metas if needle in meta.name.lower()]
    if args.limit is not None:
        metas = metas[: max(0, args.limit)]
    if fmt == "json":
        _dump_json([meta.to_dict() for meta in metas])
        return 0
    if not metas:
        _out(paint("(no series)", dim=True))
        return 0
    rows = [
        [
            meta.name,
            human_si(meta.points),
            human_si(meta.blocks),
            human_bytes(meta.size_bytes),
            format_time(meta.min_ts) if meta.min_ts is not None else "-",
            format_time(meta.max_ts) if meta.max_ts is not None else "-",
        ]
        for meta in metas
    ]
    _out(
        _table(
            args,
            ["SERIES", "POINTS", "BLOCKS", "SIZE", "MIN TS", "MAX TS"],
            rows,
            ["left", "right", "right", "right", "left", "left"],
        )
    )
    _out(paint(f"{len(metas)} series", dim=True))
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    """Print the one-screen store summary."""
    path = os.fspath(args.path)
    with _open_read(path) as store:
        stats = store.stats()
    if args.json:
        _dump_json(stats.to_dict())
        return 0
    span = "-"
    if stats.min_ts is not None and stats.max_ts is not None:
        span = human_duration(stats.max_ts - stats.min_ts)
    points = max(int(stats.points), 1)
    bits_per_point = stats.size_bytes * 8.0 / points
    rows: list[list[object]] = [
        ["path", stats.path],
        ["format", f"v{stats.format_version}"],
        ["created", format_time(stats.created_ns)],
        ["size", human_bytes(stats.size_bytes)],
        ["series", human_si(stats.series_count)],
        ["blocks", human_si(stats.block_count)],
        ["records", human_si(stats.record_count)],
        ["points", human_si(stats.points)],
        ["deleted", human_si(stats.deleted_points)],
        ["span", span],
        ["bits/point", f"{bits_per_point:.2f}"],
        ["lock", stats.lock_state],
    ]
    _out(paint(f"{PROG} stats", bold=True) + "  " + paint(str(path), dim=True))
    _out(_table(args, ["FIELD", "VALUE"], rows, ["left", "left"]))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Deep integrity check; exit code 3 when corruption is found."""
    path = os.fspath(args.path)
    with _open_read(path) as store:
        report = store.verify(deep=not args.shallow)
    if args.json:
        _dump_json(report.to_dict())
    else:
        verdict = (
            paint("ok", fg="green", bold=True)
            if report.ok
            else paint("CORRUPT", fg="red", bold=True)
        )
        _out(f"{paint(str(path), bold=True)}  {verdict}  {report.duration_ms:.1f}ms")
        rows: list[list[object]] = [
            ["records", human_si(report.record_count)],
            ["series", human_si(report.series_count)],
            ["blocks", human_si(report.block_count)],
            ["points", human_si(report.points)],
            ["wasted", human_bytes(report.wasted_bytes)],
        ]
        _out(_table(args, ["FIELD", "VALUE"], rows, ["left", "left"]))
        for message in report.errors:
            _out(paint(f"  error: {message}", fg="red"))
        for message in report.repairs:
            _out(paint(f"  repair: {message}", fg="yellow"))
    return 0 if report.ok else 3


def cmd_compact(args: argparse.Namespace) -> int:
    """Rewrite the store and report before/after sizes.

    Without ``--target`` the store is compacted in place.  With ``--target`` the
    original is left untouched: the file is copied to a temporary sibling, that
    copy is compacted, and the result is moved onto ``--target``.
    """
    path = os.fspath(args.path)
    if args.target is None:
        with _open_write(path) as store:
            report = store.compact()
    else:
        target = os.fspath(args.target)
        scratch = f"{target}.compact-tmp"
        if os.path.exists(scratch):
            os.unlink(scratch)
        try:
            _copy_file(path, scratch)
            with _open_write(scratch) as store:
                report = store.compact()
            os.replace(scratch, target)
        except BaseException:
            if os.path.exists(scratch):
                os.unlink(scratch)
            raise
        report.output_path = target
        report.after_bytes = os.path.getsize(target)
    if args.json:
        _dump_json(report.to_dict())
        return 0
    saved = report.before_bytes - report.after_bytes
    percent = (saved / report.before_bytes * 100.0) if report.before_bytes else 0.0
    _out(paint("compacted", fg="green", bold=True) + f" {report.output_path}")
    rows: list[list[object]] = [
        ["before", human_bytes(report.before_bytes)],
        ["after", human_bytes(report.after_bytes)],
        ["saved", f"{human_bytes(saved)} ({percent:.1f}%)"],
        ["series", human_si(report.series)],
        ["blocks", human_si(report.blocks)],
        ["points", human_si(report.points)],
        ["records", f"{human_si(report.records_before)} -> {human_si(report.records_after)}"],
        ["duration", f"{report.duration_ms:.1f}ms"],
    ]
    _out(_table(args, ["FIELD", "VALUE"], rows, ["left", "left"]))
    return 0


def cmd_chart(args: argparse.Namespace) -> int:
    """Plot the first matching series as braille."""
    path = os.fspath(args.path)
    start, end, step = _resolve_range(args)
    with _open_read(path) as store:
        result = Query(store).query(args.expr, start=start, end=end, step=step, limit=args.limit)
    if result.is_empty:
        _out(paint(f"no data for {result.expr}", dim=True))
        return 0
    _render_plot(result.series[0], result, args)
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    """Poll for new samples and print them until Ctrl-C (or ``--count``)."""
    path = os.fspath(args.path)
    interval = parse_duration(args.interval) / 1e9
    last_seen: dict[str, int] = {}
    polls = 0
    store = _open_read(path)
    try:
        while True:
            if args.count is not None and polls >= max(0, args.count):
                break
            polls += 1
            store.refresh()
            result = Query(store).instant(args.expr)
            for series in result.series:
                if not series.points:
                    continue
                point = series.points[-1]
                previous = last_seen.get(series.name)
                if previous is not None and point.ts <= previous:
                    continue
                last_seen[series.name] = point.ts
                _out(
                    paint(format_time(point.ts), dim=True)
                    + "  "
                    + paint(series.name, bold=True)
                    + "  "
                    + fmt_value(point.value)
                )
            if args.count is not None and polls >= max(0, args.count):
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    """Hand the terminal to :mod:`granuledb.tui`, degrading gracefully."""
    path = os.fspath(args.path)
    if not sys.stdout.isatty():
        _err("tui needs a terminal; try 'granule query PATH EXPR --format chart' instead")
        return 2
    try:
        from .tui import run as run_tui
    except ImportError:  # pragma: no cover - tui.py always ships
        _err("the tui module is not available in this install")
        return 2
    try:
        return int(run_tui(path, expr=args.expr))
    except GranuleError as exc:
        _err(str(exc))
        return 2


# --------------------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------------------

_COMMANDS = {
    "init": cmd_init,
    "write": cmd_write,
    "import": cmd_import,
    "query": cmd_query,
    "series": cmd_series,
    "stats": cmd_stats,
    "verify": cmd_verify,
    "compact": cmd_compact,
    "chart": cmd_chart,
    "tail": cmd_tail,
    "tui": cmd_tui,
    "version": cmd_version,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``granule`` and return its exit code instead of raising ``SystemExit``."""
    saved_env = {key: os.environ.get(key) for key in ("NO_COLOR", "GRANULE_FORCE_COLOR")}
    try:
        if argv is None:
            argv = sys.argv[1:]
        try:
            args = build_parser().parse_args(argv)
        except _ParserExit as exc:
            if exc.message:
                sys.stderr.write(exc.message.rstrip("\n") + "\n")
            return int(exc.status)

        color = getattr(args, "color", None)
        if color is True:
            os.environ["GRANULE_FORCE_COLOR"] = "1"
            os.environ.pop("NO_COLOR", None)
        elif color is False:
            os.environ["NO_COLOR"] = "1"
            os.environ.pop("GRANULE_FORCE_COLOR", None)

        handler = _COMMANDS.get(getattr(args, "command", ""))
        if handler is None:  # pragma: no cover - subparsers are required
            sys.stderr.write(f"{PROG}: unknown command\n")
            return 1
        try:
            return int(handler(args))
        except GranuleError as exc:
            _err(str(exc))
            return 2
        except BrokenPipeError:  # pragma: no cover - depends on the reader closing early
            return 0
        except OSError as exc:
            _err(str(exc))
            return 2
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            return 130
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
