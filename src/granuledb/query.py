"""PromQL-flavoured selector + expression engine for GranuleDB.

The module is **structurally typed**: it never imports :mod:`granuledb.storage`
and only relies on two methods of the object handed to :class:`Query`:

* ``series() -> list[meta]`` where each meta exposes ``name``, ``metric`` and
  ``labels``;
* ``read(name, start=..., end=...) -> iterable[(ts, value)]`` yielding the
  stored points of one series, half-open ``[start, end)``.

Any object satisfying that shape works (the tests use a hand-written fake), so
this file can be developed and tested independently of the storage engine.

Supported grammar (whitespace-insensitive)::

    expr      := agg_expr | func_expr | selector
    selector  := metric ( "{" matcher ("," matcher)* "}" )? ( "[" duration "]" )?
    matcher   := label ("=" | "!=" | "=~" | "!~") string
    agg_expr  := aggname ( "(" expr ")" | "(" expr "," number ")" )
                 ( "by" | "without" )? "(" labels ")"
    func_expr := funcname "(" ( selector | number | nothing ) ( "," number )? ")"
    number    := decimal float, duration := number (ms|s|m|h|d|w)

Aggregations may write the grouping clause on either side of the argument
list, so both ``sum by (job) (rate(x[5m]))`` and ``sum(rate(x[5m])) by (job)``
parse.  Grouping attached to a *function* call (``rate(x[5m]) by (y)``) is not
valid and raises :class:`QueryError` naming the offending position.

Documented semantic choices (see also the individual docstrings):

* ``query()`` walks the grid ``start + i*step`` while ``<= end`` (inclusive
  end); when ``end <= start`` the grid collapses to the single point ``start``.
* ``step=None`` becomes ``max(1_000_000_000, (end - start) // 500)``: one
  second, then one five-hundredth of the span, i.e. at most 501 grid points.
  The effective step is what :class:`QueryResult` reports.
* Every window is half-open ``(t - width, t]``.
* An instant selector yields the last sample inside ``(t - lookback, t]``.
* Instants at which a series has no sample produce no :class:`Point` at all;
  series whose every grid point is empty are dropped from the result.
* ``by``/``without`` grouping drops the metric name (per the internal
  contract): a group is named after its label set, e.g. ``{job="api"}``, and
  the ungrouped aggregate is named ``{}``.  ``Series.metric`` is then ``""``.
* ``topk``/``bottomk`` keep the original series identity and emit, per grid
  point, only the k selected series.
* ``rate``/``increase``/... return ``nan`` when the window holds too few
  samples; an *empty* window yields no point.
"""

from __future__ import annotations

import bisect
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol, Sequence

from .aggregate import (
    AGGREGATORS,
    FUNCTIONS,
    RANGE_FUNCTIONS,
    aggregate,
    extrapolated_rate,
)
from .errors import AggregationError, QueryError

__all__ = [
    "DEFAULT_LOOKBACK",
    "DEFAULT_MAX_SERIES",
    "MAX_GRID_POINTS",
    "MIN_STEP_NS",
    "PARSE_CACHE_SIZE",
    "AggregationExpr",
    "FunctionExpr",
    "Match",
    "NumberExpr",
    "ParsedExpr",
    "Point",
    "Query",
    "QueryResult",
    "SelectorExpr",
    "Series",
    "StoreLike",
    "VectorSelector",
    "clear_parse_cache",
    "parse_expression",
]


# --------------------------------------------------------------------------
# public constants
# --------------------------------------------------------------------------

DEFAULT_LOOKBACK: int = 300_000_000_000
"""Default instant lookback: five minutes, in nanoseconds."""

DEFAULT_MAX_SERIES: int = 100_000
"""Default ceiling on the number of series one query may touch."""

MIN_STEP_NS: int = 1_000_000_000
"""Smallest step a ``step=None`` query will pick: one second."""

MAX_GRID_POINTS: int = 100_000
"""Hard ceiling on the evaluation grid size (guards against ``step=1``)."""

PARSE_CACHE_SIZE: int = 256
"""Number of parsed expressions kept in the LRU parse cache."""

_MATCH_OPS = ("=", "!=", "=~", "!~")
_REGEX_OPS = ("=~", "!~")
_AGG_NAMES = frozenset(AGGREGATORS) | frozenset({"topk", "bottomk"})
_PARAM_FUNCTIONS = frozenset({"clamp_min", "clamp_max", "quantile_over_time"})
_SCALAR_ARG_FUNCTIONS = frozenset({"abs", "sqrt", "clamp_min", "clamp_max"})
_TOP_AGGREGATIONS = frozenset({"topk", "bottomk"})
_PARAM_AGGREGATIONS = frozenset({"quantile", "topk", "bottomk"})


# --------------------------------------------------------------------------
# structural typing
# --------------------------------------------------------------------------


class StoreLike(Protocol):
    """The two-method slice of ``storage.Store`` this module needs."""

    def series(self) -> list[Any]:
        """Return one metadata object per known series, in stable order."""
        ...

    def read(
        self, name: str, *, start: int | None = None, end: int | None = None
    ) -> Iterable[tuple[int, float]]:
        """Yield ``(ts, value)`` inside ``[start, end)`` in ascending order."""
        ...


# --------------------------------------------------------------------------
# result types
# --------------------------------------------------------------------------


def _json_number(value: float) -> float | None:
    """Return *value* if it is finite, else ``None`` (strict-JSON wire form)."""
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    return numeric


@dataclass(frozen=True)
class Point:
    """One evaluated sample: nanosecond timestamp and float value."""

    ts: int
    value: float

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-safe representation of this point.

        A non-finite value (``nan`` or an infinity) becomes ``None`` so the
        dict is valid strict JSON: ``json.dumps`` must never be asked to emit
        a bare ``NaN`` token, which most parsers reject.
        """
        return {"ts": int(self.ts), "value": _json_number(self.value)}


@dataclass
class Series:
    """One named time series of the result set."""

    name: str
    metric: str
    labels: dict[str, str]
    points: list[Point]

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-safe representation of this series."""
        return {
            "name": self.name,
            "metric": self.metric,
            "labels": dict(self.labels),
            "points": [p.to_dict() for p in self.points],
        }

    def values(self) -> list[float]:
        """Return the point values only, in timestamp order."""
        return [p.value for p in self.points]

    def __len__(self) -> int:
        """Number of points in this series."""
        return len(self.points)


@dataclass
class QueryResult:
    """The outcome of :meth:`Query.query` or :meth:`Query.instant`."""

    expr: str
    start: int
    end: int
    step: int | None
    series: list[Series]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-safe envelope described in the internal contract.

        Values are already wire-safe: a non-finite float is emitted as ``None``
        (see :meth:`Point.to_dict`), so the dict is valid strict JSON and
        ``json.dumps`` never needs ``allow_nan``.
        """
        return {
            "expr": self.expr,
            "start": int(self.start),
            "end": int(self.end),
            "step": None if self.step is None else int(self.step),
            "warnings": list(self.warnings),
            "series": [s.to_dict() for s in self.series],
        }

    @property
    def is_empty(self) -> bool:
        """True when no series produced a single point."""
        return not any(len(s.points) for s in self.series)


# --------------------------------------------------------------------------
# selectors
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Match:
    """One label matcher: ``label op value``.

    Regex matchers are compiled once, at parse time, anchored so that they must
    match the *whole* label value (``^(?:pattern)$``), and that compiled object
    is carried in ``_regex`` (excluded from equality, it is derived state).
    """

    label: str
    op: str
    value: str
    _regex: "re.Pattern[str] | None" = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.op not in _MATCH_OPS:
            raise QueryError("unknown match operator %r" % (self.op,))
        if self.op in _REGEX_OPS and self._regex is None:
            try:
                compiled = re.compile("^(?:%s)$" % self.value)
            except re.error as exc:
                raise QueryError("invalid regular expression %r: %s" % (self.value, exc)) from exc
            object.__setattr__(self, "_regex", compiled)

    def matches(self, labels: dict[str, str], metric: str) -> bool:
        """Return whether this matcher accepts the given label set."""
        if self.label == "__name__":
            actual: str | None = metric
        else:
            actual = labels.get(self.label)
        text = "" if actual is None else actual
        if self.op == "=":
            return text == self.value
        if self.op == "!=":
            return text != self.value
        pattern = self._regex
        if pattern is None:  # pragma: no cover - __post_init__ guarantees it
            return False
        hit = pattern.fullmatch(text) is not None
        return hit if self.op == "=~" else not hit

    def to_dict(self) -> dict[str, str]:
        """Return ``{"label": ..., "op": ..., "value": ...}``."""
        return {"label": self.label, "op": self.op, "value": self.value}


@dataclass(frozen=True)
class VectorSelector:
    """A parsed ``metric{...}[range]`` selector.

    ``metric`` is ``None`` for a wildcard-only selector such as ``{job="api"}``;
    ``range_ns`` is ``None`` for an instant selector.  Both ``matchers`` and the
    instance are immutable so a parsed expression can be cached and shared.

    A matcher on ``__name__`` is matched against the metric name, mirroring
    PromQL.
    """

    metric: str | None
    matchers: tuple[Match, ...] = ()
    range_ns: int | None = None

    def matches(self, series_name: str) -> bool:
        """Return whether the canonical series name satisfies this selector."""
        metric, labels = parse_series_name(series_name)
        if self.metric is not None and metric != self.metric:
            return False
        for matcher in self.matchers:
            if not matcher.matches(labels, metric):
                return False
        return True

    @property
    def has_range(self) -> bool:
        """True when the selector carries a ``[duration]`` suffix."""
        return self.range_ns is not None


# --------------------------------------------------------------------------
# canonical series names (a local, dependency-free reader)
# --------------------------------------------------------------------------


_ESCAPE_IN = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}


def parse_series_name(name: str) -> tuple[str, dict[str, str]]:
    """Split a canonical ``metric{k="v"}`` name into ``(metric, labels)``.

    Deliberately duplicated from :mod:`granuledb.series` so the query layer
    keeps working while that module is unavailable; the accepted syntax is the
    canonical one written by ``format_series_name``.  Malformed input degrades
    to whatever labels could be read rather than raising, because matching is
    a read-only filter and must never take down a query.
    """
    text = name.strip()
    brace = text.find("{")
    if brace < 0:
        return text, {}
    metric = text[:brace].strip()
    labels: dict[str, str] = {}
    index = brace + 1
    length = len(text)
    while index < length:
        while index < length and text[index] in " \t":
            index += 1
        if index >= length or text[index] == "}":
            break
        start = index
        while index < length and (text[index].isalnum() or text[index] in "_:"):
            index += 1
        key = text[start:index]
        while index < length and text[index] in " \t":
            index += 1
        if not key or index >= length or text[index] != "=":
            break
        index += 1
        while index < length and text[index] in " \t":
            index += 1
        if index >= length or text[index] != '"':
            break
        index += 1
        chars: list[str] = []
        closed = False
        while index < length:
            char = text[index]
            if char == "\\" and index + 1 < length:
                chars.append(_ESCAPE_IN.get(text[index + 1], text[index + 1]))
                index += 2
                continue
            if char == '"':
                index += 1
                closed = True
                break
            chars.append(char)
            index += 1
        if not closed:
            break
        labels[key] = "".join(chars)
        while index < length and text[index] in " \t,":
            index += 1
    return metric, labels


def quote_label_value(value: str) -> str:
    """Escape a label value for canonical output (``\\``, ``"``, newline)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def format_group_name(labels: dict[str, str]) -> str:
    """Render a grouping label set as an (unmetric'd) series name.

    ``{"job": "api"}`` becomes ``{job="api"}``; an empty set becomes ``{}``.
    This is the naming rule for ``by``/``without`` output series: the metric
    name is intentionally dropped, exactly as the internal contract states.
    """
    if not labels:
        return "{}"
    inner = ", ".join(
        "%s=%s" % (key, '"%s"' % quote_label_value(labels[key])) for key in sorted(labels)
    )
    return "{%s}" % inner


# --------------------------------------------------------------------------
# parsed expression nodes
# --------------------------------------------------------------------------


class ParsedExpr:
    """Base class of the parsed-expression tree."""

    text: str


@dataclass(frozen=True)
class SelectorExpr(ParsedExpr):
    """A bare vector selector."""

    selector: VectorSelector
    text: str


@dataclass(frozen=True)
class FunctionExpr(ParsedExpr):
    """A call to one of the scalar / range functions in ``aggregate.FUNCTIONS``."""

    name: str
    arg: Any
    param: float | None
    text: str


@dataclass(frozen=True)
class AggregationExpr(ParsedExpr):
    """An aggregation, optionally grouped with ``by`` or ``without``."""

    name: str
    arg: ParsedExpr
    grouping: str | None
    labels: tuple[str, ...]
    param: float | None
    text: str


@dataclass(frozen=True)
class NumberExpr(ParsedExpr):
    """A bare number, only legal as a function argument."""

    value: float
    text: str


# --------------------------------------------------------------------------
# lexing helpers
# --------------------------------------------------------------------------


_IDENT_RE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_LABEL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_DURATION_RE = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(ms|s|m|h|d|w)")

_DURATION_UNITS: dict[str, int] = {
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
    "d": 86_400_000_000_000,
    "w": 604_800_000_000_000,
}


class _Parser:
    """A small recursive-descent parser over the raw expression string."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.length = len(text)
        self.pos = 0

    # -- low level ---------------------------------------------------------

    def _skip_ws(self) -> None:
        text, length = self.text, self.length
        while self.pos < length and text[self.pos] in " \t\r\n":
            self.pos += 1

    def _peek(self) -> str:
        """Skip whitespace and return the next character (``""`` at EOF)."""
        self._skip_ws()
        if self.pos >= self.length:
            return ""
        return self.text[self.pos]

    def _describe(self, pos: int) -> str:
        if pos >= self.length:
            return "end of expression"
        match = _IDENT_RE.match(self.text, pos)
        if match is not None:
            return repr(match.group(0))
        return repr(self.text[pos])

    def _unexpected(self, expected: str, pos: int | None = None) -> "QueryError":
        where = self.pos if pos is None else pos
        return QueryError(
            "unexpected %s at position %d; expected %s" % (self._describe(where), where, expected)
        )

    def _fail(self, message: str, pos: int | None = None) -> "QueryError":
        where = self.pos if pos is None else pos
        return QueryError("%s at position %d" % (message, where))

    def _expect(self, char: str) -> None:
        if self._peek() != char:
            raise self._unexpected("%r" % char)
        self.pos += 1

    def _slice(self, start: int) -> str:
        return self.text[start : self.pos].strip()

    def _read_ident(self) -> str | None:
        self._skip_ws()
        match = _IDENT_RE.match(self.text, self.pos)
        if match is None:
            return None
        self.pos = match.end()
        return match.group(0)

    def _peek_ident(self) -> str | None:
        self._skip_ws()
        match = _IDENT_RE.match(self.text, self.pos)
        return None if match is None else match.group(0)

    def _read_label(self) -> str | None:
        self._skip_ws()
        match = _LABEL_RE.match(self.text, self.pos)
        if match is None:
            return None
        self.pos = match.end()
        return match.group(0)

    def _read_duration(self) -> int:
        self._skip_ws()
        start = self.pos
        total = 0.0
        segments = 0
        while True:
            match = _DURATION_RE.match(self.text, self.pos)
            if match is None:
                break
            unit = match.group(1)
            number = float(self.text[self.pos : match.end() - len(unit)])
            if number < 0:
                raise self._fail("duration must be positive", start)
            total += number * _DURATION_UNITS[unit]
            segments += 1
            self.pos = match.end()
            self._skip_ws()
            if not self.text[self.pos : self.pos + 1].isdigit():
                break
        if not segments:
            # Consume the offending run so the message can quote it.
            while self.pos < self.length and self.text[self.pos] not in "]) ,":
                self.pos += 1
            raise self._fail("invalid duration %r" % (self.text[start : self.pos],), start)
        if total <= 0.0:
            raise self._fail("duration must be positive", start)
        return int(round(total))

    def _read_number(self) -> float:
        self._skip_ws()
        match = _NUMBER_RE.match(self.text, self.pos)
        if match is None:
            raise self._unexpected("a number")
        self.pos = match.end()
        return float(match.group(0))

    def _at_number_start(self) -> bool:
        """Peek whether the next token starts a numeric literal."""
        self._skip_ws()
        if self.pos >= self.length:
            return False
        char = self.text[self.pos]
        return char.isdigit() or char in "+-."

    def _read_string(self) -> str:
        self._skip_ws()
        if self.pos >= self.length:
            raise self._unexpected("a quoted string")
        quote = self.text[self.pos]
        if quote == "`":
            start = self.pos
            self.pos += 1
            end = self.text.find("`", self.pos)
            if end < 0:
                raise self._fail("unterminated raw string", start)
            value = self.text[self.pos : end]
            self.pos = end + 1
            return value
        if quote not in "\"'":
            raise self._unexpected("a quoted string")
        start = self.pos
        self.pos += 1
        chars: list[str] = []
        while self.pos < self.length:
            char = self.text[self.pos]
            if char == "\\":
                if self.pos + 1 >= self.length:
                    raise self._fail("unterminated escape sequence", start)
                nxt = self.text[self.pos + 1]
                if nxt not in _ESCAPE_IN:
                    raise self._fail("invalid escape sequence %r" % ("\\" + nxt,), self.pos)
                chars.append(_ESCAPE_IN[nxt])
                self.pos += 2
                continue
            if char == quote:
                self.pos += 1
                return "".join(chars)
            chars.append(char)
            self.pos += 1
        raise self._fail("unterminated string", start)

    # -- grammar -----------------------------------------------------------

    def parse(self) -> ParsedExpr:
        """Parse the whole string, rejecting trailing input."""
        self._skip_ws()
        if self.pos >= self.length:
            raise QueryError("empty expression at position 0")
        node = self._parse_expression()
        self._skip_ws()
        if self.pos < self.length:
            raise self._unexpected("end of expression")
        return node

    def _parse_expression(self) -> ParsedExpr:
        self._skip_ws()
        start = self.pos
        if self.pos < self.length and self.text[self.pos] == "{":
            selector = self._parse_selector(None)
            return SelectorExpr(selector=selector, text=self._slice(start))
        name = self._read_ident()
        if name is None:
            raise self._unexpected("a selector, function call or aggregation")
        next_char = self._peek()
        if name in _AGG_NAMES and (next_char == "(" or self._grouping_ahead()):
            return self._parse_aggregation(name, start)
        if next_char == "(":
            if name not in FUNCTIONS:
                raise self._fail("unknown function %r" % (name,), start)
            return self._parse_function(name, start)
        selector = self._parse_selector(name)
        return SelectorExpr(selector=selector, text=self._slice(start))

    def _grouping_ahead(self) -> bool:
        peeked = self._peek_ident()
        return peeked in ("by", "without")

    def _parse_aggregation(self, name: str, start: int) -> ParsedExpr:
        grouping: str | None = None
        labels: tuple[str, ...] = ()
        if self._grouping_ahead():
            grouping, labels = self._parse_grouping()
        self._expect("(")
        param: float | None = None
        body: ParsedExpr
        self._skip_ws()
        first_char = self.text[self.pos] if self.pos < self.length else ""
        if (
            first_char
            and name in _PARAM_AGGREGATIONS
            and (first_char in "+-." or first_char.isdigit())
        ):
            # PromQL argument order: ``quantile(0.9, x)`` / ``topk(3, x)``.
            # Only the aggregations that take a parameter may start with a
            # number, so ``sum(5)`` stays an aggregation over a constant.
            param = self._read_number()
            if self._peek() != ",":
                raise self._unexpected("',' after the numeric argument")
            self.pos += 1
            body = self._parse_expression()
        else:
            body = self._parse_expression()
            if self._peek() == ",":
                self.pos += 1
                param = self._read_number()
                if self._peek() != ")":
                    raise self._unexpected("')'")
        self._expect(")")
        if grouping is None and self._grouping_ahead():
            grouping, labels = self._parse_grouping()
        if name in _PARAM_AGGREGATIONS and param is None:
            raise self._fail("aggregation %r requires a second numeric argument" % (name,))
        if param is not None and name not in _PARAM_AGGREGATIONS:
            raise self._fail("aggregation %r takes a single argument" % (name,))
        return AggregationExpr(
            name=name,
            arg=body,
            grouping=grouping,
            labels=labels,
            param=param,
            text=self._slice(start),
        )

    def _parse_grouping(self) -> tuple[str, tuple[str, ...]]:
        keyword_pos = self.pos
        keyword = self._read_ident()
        if keyword not in ("by", "without"):
            raise self._unexpected("'by' or 'without'", keyword_pos)
        self._expect("(")
        labels: list[str] = []
        if self._peek() == ")":
            self.pos += 1
            return keyword, ()
        while True:
            label = self._read_label()
            if label is None:
                raise self._unexpected("a label name")
            if label not in labels:
                labels.append(label)
            if self._peek() == ",":
                comma = self.pos
                self.pos += 1
                if self._peek() == ")":
                    raise self._fail("trailing comma in label list", comma)
                continue
            break
        self._expect(")")
        return keyword, tuple(labels)

    def _parse_function(self, name: str, start: int) -> ParsedExpr:
        self._expect("(")
        argument: ParsedExpr | None = None
        param: float | None = None
        if name == "quantile_over_time":
            # Both `quantile_over_time(0.9, x[5m])` (PromQL order) and
            # `quantile_over_time(x[5m], 0.9)` (the aggregate.py signature).
            if self._at_number_start():
                param = self._read_number()
                self._expect(",")
                argument = self._parse_function_argument(name)
            else:
                argument = self._parse_function_argument(name)
                self._expect(",")
                param = self._read_number()
        elif self._peek() != ")":
            argument = self._parse_function_argument(name)
            if self._peek() == ",":
                self.pos += 1
                param = self._read_number()
        self._expect(")")
        if name in _PARAM_FUNCTIONS and param is None:
            raise self._fail("function %r requires a second numeric argument" % (name,))
        if param is not None and name not in _PARAM_FUNCTIONS:
            raise self._fail("function %r takes a single argument" % (name,))
        return FunctionExpr(name=name, arg=argument, param=param, text=self._slice(start))

    def _parse_function_argument(self, name: str) -> ParsedExpr:
        self._skip_ws()
        start = self.pos
        if self.pos < self.length:
            char = self.text[self.pos]
            if char in "+-." or char.isdigit():
                value = self._read_number()
                return NumberExpr(value=value, text=self._slice(start))
        argument = self._parse_expression()
        if not isinstance(argument, (SelectorExpr, NumberExpr)):
            raise self._fail("function %r accepts only a selector or a number" % (name,), start)
        return argument

    def _parse_selector(self, metric: str | None) -> VectorSelector:
        self._skip_ws()
        matchers: list[Match] = []
        if self._peek() == "{":
            self.pos += 1
            if self._peek() == "}":
                raise self._unexpected("a label matcher", self.pos)
            while True:
                matchers.append(self._parse_matcher())
                if self._peek() == ",":
                    comma = self.pos
                    self.pos += 1
                    if self._peek() == "}":
                        raise self._fail("trailing comma in matcher list", comma)
                    continue
                break
            self._expect("}")
        range_ns: int | None = None
        if self._peek() == "[":
            bracket = self.pos
            self.pos += 1
            range_ns = self._read_duration()
            if self._peek() != "]":
                raise self._unexpected("']'")
            self.pos += 1
            if range_ns <= 0:  # pragma: no cover - _read_duration rejects this
                raise self._fail("empty range selector", bracket)
        return VectorSelector(metric=metric, matchers=tuple(matchers), range_ns=range_ns)

    def _parse_matcher(self) -> Match:
        label = self._read_label()
        if label is None:
            raise self._unexpected("a label name")
        self._skip_ws()
        op = ""
        for candidate in ("=~", "!~", "!=", "="):
            if self.text.startswith(candidate, self.pos):
                op = candidate
                break
        if not op:
            raise self._unexpected("a match operator")
        op_pos = self.pos
        self.pos += len(op)
        value = self._read_string()
        compiled: "re.Pattern[str] | None" = None
        if op in _REGEX_OPS:
            try:
                compiled = re.compile("^(?:%s)$" % value)
            except re.error as exc:
                raise self._fail(
                    "invalid regular expression %r (%s)" % (value, exc), op_pos
                ) from exc
        return Match(label=label, op=op, value=value, _regex=compiled)


def parse_expression(expr: str) -> ParsedExpr:
    """Parse *expr* into an immutable :class:`ParsedExpr` tree.

    Parsed trees are immutable and shared, so the result is memoised in a
    bounded LRU cache of :data:`PARSE_CACHE_SIZE` entries; the same text
    yields the very same object while it stays resident.
    """
    if not isinstance(expr, str):
        raise QueryError("expression must be a string, got %r" % (type(expr).__name__,))
    cached = _cache_lookup(expr)
    if cached is not None:
        return cached
    node = _Parser(expr).parse()
    _cache_store(expr, node)
    return node


# --------------------------------------------------------------------------
# parse cache
# --------------------------------------------------------------------------


_PARSE_CACHE: "OrderedDict[str, ParsedExpr]" = OrderedDict()


def clear_parse_cache() -> None:
    """Empty the shared parse cache (mainly useful between tests)."""
    _PARSE_CACHE.clear()


def _cache_lookup(expr: str) -> ParsedExpr | None:
    node = _PARSE_CACHE.get(expr)
    if node is None:
        return None
    _PARSE_CACHE.move_to_end(expr)
    return node


def _cache_store(expr: str, node: ParsedExpr) -> None:
    _PARSE_CACHE[expr] = node
    _PARSE_CACHE.move_to_end(expr)
    while len(_PARSE_CACHE) > PARSE_CACHE_SIZE:
        _PARSE_CACHE.popitem(last=False)


# --------------------------------------------------------------------------
# evaluation internals
# --------------------------------------------------------------------------


@dataclass
class _EvalSeries:
    """A grid-aligned working series; ``None`` marks "no sample here"."""

    name: str
    metric: str
    labels: dict[str, str]
    values: list[Any]


def _meta_name(meta: Any) -> str:
    return str(getattr(meta, "name", ""))


def _meta_metric(meta: Any, name: str) -> str:
    metric = getattr(meta, "metric", None)
    if isinstance(metric, str):
        return metric
    return parse_series_name(name)[0]


def _meta_labels(meta: Any, name: str) -> dict[str, str]:
    labels = getattr(meta, "labels", None)
    if isinstance(labels, dict):
        return dict(labels)
    return parse_series_name(name)[1]


def _build_grid(start: int, end: int, step: int, warnings: list[str]) -> list[int]:
    """Build the inclusive evaluation grid."""
    if end <= start:
        return [start]
    if step < 1:
        step = 1
    count = (end - start) // step + 1
    if count > MAX_GRID_POINTS:
        warnings.append("grid truncated to %d points" % MAX_GRID_POINTS)
        count = MAX_GRID_POINTS
    return [start + index * step for index in range(count)]


class Query:
    """Parse and evaluate expressions against a (duck-typed) store."""

    def __init__(self, store: StoreLike, *, max_series: int = DEFAULT_MAX_SERIES) -> None:
        if max_series < 1:
            raise QueryError("max_series must be positive, got %r" % (max_series,))
        self._store = store
        self._max_series = int(max_series)

    # -- parsing -----------------------------------------------------------

    def parse(self, expr: str) -> ParsedExpr:
        """Parse *expr*, memoising the immutable tree in a 256-entry LRU.

        Raises :class:`QueryError` (or its subclass
        :class:`AggregationError`) with the offending position on bad input.
        """
        return parse_expression(expr)

    # -- cheap metadata access --------------------------------------------

    def _all_metas(self) -> list[Any]:
        # ``or ()`` keeps a duck-typed store that answers ``None`` behaved like
        # one with no series, without asserting anything the Protocol forbids.
        return list(self._store.series() or ())

    def _matching_metas(
        self, selector: VectorSelector, warnings: list[str] | None = None
    ) -> list[Any]:
        matched = [meta for meta in self._all_metas() if selector.matches(_meta_name(meta))]
        cap = self._max_series
        if warnings is not None and len(matched) > cap:
            warnings.append("series limit reached (max_series=%d)" % cap)
        return matched[:cap]

    # -- raw sample loading ------------------------------------------------

    def _load(
        self,
        selector: VectorSelector,
        grid: Sequence[int],
        width: int,
        warnings: list[str] | None = None,
    ) -> list[tuple[Any, list[int], list[float]]]:
        """Read every matching series once, over the union of all windows."""
        metas = self._matching_metas(selector, warnings)
        if not metas or not grid:
            return []
        read_start = grid[0] - width
        read_end = grid[-1] + 1
        loaded: list[tuple[Any, list[int], list[float]]] = []
        for meta in metas:
            samples = list(self._store.read(_meta_name(meta), start=read_start, end=read_end))
            if not samples:
                continue
            samples.sort(key=lambda item: item[0])
            timestamps = [int(item[0]) for item in samples]
            values = [float(item[1]) for item in samples]
            loaded.append((meta, timestamps, values))
        return loaded

    # -- expression evaluation --------------------------------------------

    def _evaluate(
        self, node: ParsedExpr, grid: Sequence[int], lookback: int, warnings: list[str]
    ) -> list[_EvalSeries]:
        if isinstance(node, SelectorExpr):
            return self._eval_selector(node, grid, lookback, warnings)
        if isinstance(node, FunctionExpr):
            return self._eval_function(node, grid, lookback, warnings)
        if isinstance(node, AggregationExpr):
            return self._eval_aggregation(node, grid, lookback, warnings)
        if isinstance(node, NumberExpr):
            return [
                _EvalSeries(
                    name="",
                    metric="",
                    labels={},
                    values=[float(node.value) for _ in grid],
                )
            ]
        raise QueryError("unsupported expression %r" % (node,))

    def _eval_selector(
        self, node: SelectorExpr, grid: Sequence[int], lookback: int, warnings: list[str]
    ) -> list[_EvalSeries]:
        selector = node.selector
        if selector.range_ns is not None:
            raise QueryError(
                "range selector %r is only valid as the argument of a range function" % (node.text,)
            )
        width = lookback
        loaded = self._load(selector, grid, width, warnings)
        result: list[_EvalSeries] = []
        for meta, timestamps, values in loaded:
            name = _meta_name(meta)
            points: list[Any] = [None] * len(grid)
            for index, instant in enumerate(grid):
                upper = bisect.bisect_right(timestamps, instant)
                if upper and timestamps[upper - 1] > instant - width:
                    points[index] = values[upper - 1]
            if any(item is not None for item in points):
                result.append(
                    _EvalSeries(
                        name=name,
                        metric=_meta_metric(meta, name),
                        labels=_meta_labels(meta, name),
                        values=points,
                    )
                )
        return result

    def _eval_function(
        self, node: FunctionExpr, grid: Sequence[int], lookback: int, warnings: list[str]
    ) -> list[_EvalSeries]:
        function = FUNCTIONS.get(node.name)
        if function is None:  # pragma: no cover - the parser rejects these
            raise AggregationError("unknown function %r" % (node.name,))
        if node.arg is None:
            raise AggregationError("function %r needs an argument" % (node.name,))
        needs_param = node.name in _PARAM_FUNCTIONS
        if needs_param and node.param is None:
            raise AggregationError("function %r needs a second numeric argument" % (node.name,))

        if isinstance(node.arg, NumberExpr):
            if node.name in RANGE_FUNCTIONS:
                raise AggregationError(
                    "function %r needs a range selector, e.g. x[5m]" % (node.name,)
                )
            raw = float(node.arg.value)
            scalar = function(raw, node.param) if needs_param else function(raw)
            return [
                _EvalSeries(name="", metric="", labels={}, values=[float(scalar) for _ in grid])
            ]

        selector_expr = node.arg
        if not isinstance(selector_expr, SelectorExpr):  # pragma: no cover
            raise AggregationError("function %r needs a selector" % (node.name,))
        selector = selector_expr.selector

        if node.name in RANGE_FUNCTIONS:
            if selector.range_ns is None:
                raise AggregationError(
                    "function %r needs a range selector, e.g. x[5m]" % (node.name,)
                )
            loaded = self._load(selector, grid, selector.range_ns, warnings)
            extrapolate = node.name == "increase"
            result: list[_EvalSeries] = []
            for meta, timestamps, values in loaded:
                name = _meta_name(meta)
                points: list[Any] = [None] * len(grid)
                for index, instant in enumerate(grid):
                    lower = bisect.bisect_right(timestamps, instant - selector.range_ns)
                    upper = bisect.bisect_right(timestamps, instant)
                    if upper <= lower:
                        continue
                    window = list(zip(timestamps[lower:upper], values[lower:upper]))
                    if extrapolate:
                        # QUERY.md: increase() is extrapolated to the window
                        # edges; aggregate.increase() stays the *observed*
                        # increase over the covered span.
                        points[index] = float(
                            extrapolated_rate(window, instant - selector.range_ns, instant)
                        )
                        continue
                    points[index] = float(
                        function(window, node.param) if needs_param else function(window)
                    )
                if any(item is not None for item in points):
                    result.append(
                        _EvalSeries(
                            name=name,
                            metric=_meta_metric(meta, name),
                            labels=_meta_labels(meta, name),
                            values=points,
                        )
                    )
            return result

        if selector.range_ns is not None:
            raise AggregationError(
                "function %r is applied per sample; it does not accept a range "
                "selector" % (node.name,)
            )
        inner = self._eval_selector(selector_expr, grid, lookback, warnings)
        result = []
        for series in inner:
            points = [
                (function(value, node.param) if needs_param else function(value))
                if value is not None
                else None
                for value in series.values
            ]
            result.append(
                _EvalSeries(
                    name=series.name,
                    metric=series.metric,
                    labels=dict(series.labels),
                    values=points,
                )
            )
        return result

    def _eval_aggregation(
        self, node: AggregationExpr, grid: Sequence[int], lookback: int, warnings: list[str]
    ) -> list[_EvalSeries]:
        inner = self._evaluate(node.arg, grid, lookback, warnings)
        if node.name in _TOP_AGGREGATIONS:
            return self._eval_topk(node, inner, grid)
        grouped: "OrderedDict[tuple[tuple[str, str], ...], list[_EvalSeries]]" = OrderedDict()
        group_labels: "OrderedDict[tuple[tuple[str, str], ...], dict[str, str]]" = OrderedDict()
        for series in inner:
            labels = self._group_labels(series, node.grouping, node.labels)
            key = tuple(sorted(labels.items()))
            if key not in grouped:
                grouped[key] = []
                group_labels[key] = labels
            grouped[key].append(series)
        result: list[_EvalSeries] = []
        for key, members in grouped.items():
            points: list[Any] = [None] * len(grid)
            for index in range(len(grid)):
                values = [
                    member.values[index] for member in members if member.values[index] is not None
                ]
                if not values:
                    continue
                points[index] = float(aggregate(node.name, values, quantile=node.param))
            if any(item is not None for item in points):
                labels = group_labels[key]
                result.append(
                    _EvalSeries(
                        name=format_group_name(labels),
                        metric="",
                        labels=dict(labels),
                        values=points,
                    )
                )
        result.sort(key=lambda series: series.name)
        return result

    def _group_labels(
        self, series: _EvalSeries, grouping: str | None, labels: tuple[str, ...]
    ) -> dict[str, str]:
        if grouping is None:
            return {}
        if grouping == "by":
            chosen: dict[str, str] = {}
            for key in labels:
                if key == "__name__":
                    chosen[key] = series.metric
                elif key in series.labels:
                    chosen[key] = series.labels[key]
            return chosen
        dropped = set(labels)
        return {key: value for key, value in series.labels.items() if key not in dropped}

    def _eval_topk(
        self, node: AggregationExpr, inner: list[_EvalSeries], grid: Sequence[int]
    ) -> list[_EvalSeries]:
        raw = node.param
        if raw is None:  # pragma: no cover - the parser rejects this
            raise AggregationError("aggregation %r needs k" % (node.name,))
        if raw != int(raw):
            raise AggregationError("k must be an integer, got %r" % (raw,))
        k = int(raw)
        if k < 0:
            raise AggregationError("k must be non-negative, got %r" % (k,))
        top = node.name == "topk"
        selected: list[set[int]] = [set() for _ in grid]
        for index in range(len(grid)):
            candidates = [
                (position, series.values[index])
                for position, series in enumerate(inner)
                if series.values[index] is not None and not math.isnan(series.values[index])
            ]
            candidates.sort(
                key=lambda pair: (
                    -pair[1] if top else pair[1],
                    pair[0],
                )
            )
            for position, _ in candidates[:k]:
                selected[index].add(position)
        result: list[_EvalSeries] = []
        for position, series in enumerate(inner):
            points: list[Any] = [
                series.values[index] if position in selected[index] else None
                for index in range(len(grid))
            ]
            if any(item is not None for item in points):
                result.append(
                    _EvalSeries(
                        name=series.name,
                        metric=series.metric,
                        labels=dict(series.labels),
                        values=points,
                    )
                )
        return result

    # -- result assembly ---------------------------------------------------

    def _assemble(
        self,
        evaluated: list[_EvalSeries],
        grid: Sequence[int],
        limit: int | None,
        warnings: list[str],
    ) -> list[Series]:
        series_list: list[Series] = []
        for item in evaluated:
            points = [
                Point(ts=int(grid[index]), value=float(value))
                for index, value in enumerate(item.values)
                if value is not None
            ]
            if not points:
                continue
            series_list.append(
                Series(
                    name=item.name,
                    metric=item.metric,
                    labels=dict(item.labels),
                    points=points,
                )
            )
        if limit is not None and len(series_list) > limit:
            del series_list[limit:]
            warnings.append("series limit reached")
        return series_list

    # -- public API --------------------------------------------------------

    def select(
        self,
        selector: str,
        *,
        start: int | None = None,
        end: int | None = None,
        limit: int | None = None,
    ) -> list[Series]:
        """Return the raw stored points of every series the selector matches.

        Points are sorted by timestamp and honour the half-open range
        ``[start, end)`` handed to ``store.read``.  Series that have no point
        in that range are omitted, and duplicate timestamps keep the last
        value (the store already collapses them; this makes the guarantee
        local).
        """
        node = self.parse(selector)
        if not isinstance(node, SelectorExpr):
            raise QueryError("select() expects a vector selector, got %r" % (selector,))
        if node.selector.range_ns is not None:
            raise QueryError("select() does not accept a range selector")
        if limit is not None and limit < 0:
            raise QueryError("limit must be non-negative, got %r" % (limit,))
        metas = self._matching_metas(node.selector)
        if limit is not None:
            metas = metas[:limit]
        result: list[Series] = []
        for meta in metas:
            name = _meta_name(meta)
            raw = list(self._store.read(name, start=start, end=end))
            if not raw:
                continue
            raw.sort(key=lambda item: item[0])
            collapsed: list[tuple[int, float]] = []
            for timestamp, value in raw:
                point = (int(timestamp), float(value))
                if collapsed and collapsed[-1][0] == point[0]:
                    collapsed[-1] = point
                else:
                    collapsed.append(point)
            result.append(
                Series(
                    name=name,
                    metric=_meta_metric(meta, name),
                    labels=_meta_labels(meta, name),
                    points=[Point(ts=ts, value=value) for ts, value in collapsed],
                )
            )
        return result

    def query(
        self, expr: str, *, start: int, end: int, step: int | None = None, limit: int | None = None
    ) -> QueryResult:
        """Evaluate *expr* on the inclusive grid ``start .. end``.

        ``step=None`` means ``max(1s, (end - start) // 500)``; the effective
        step is reported back on the result.
        """
        if limit is not None and limit < 0:
            raise QueryError("limit must be non-negative, got %r" % (limit,))
        node = self.parse(expr)
        warnings: list[str] = []
        if step is None:
            effective = max(MIN_STEP_NS, max(1, (int(end) - int(start)) // 500))
        else:
            effective = int(step)
            if effective < 1:
                raise QueryError("step must be positive, got %r" % (step,))
        grid = _build_grid(int(start), int(end), effective, warnings)
        evaluated = self._evaluate(node, grid, DEFAULT_LOOKBACK, warnings)
        series_list = self._assemble(evaluated, grid, limit, warnings)
        return QueryResult(
            expr=expr,
            start=int(start),
            end=int(end),
            step=effective,
            series=series_list,
            warnings=warnings,
        )

    def instant(
        self, expr: str, *, at: int | None = None, lookback: int = DEFAULT_LOOKBACK
    ) -> QueryResult:
        """Evaluate *expr* at one instant (default: now).

        Instant selectors take the last sample inside ``(at - lookback, at]``;
        range functions keep using their own ``[duration]``.
        """
        if lookback <= 0:
            raise QueryError("lookback must be positive, got %r" % (lookback,))
        node = self.parse(expr)
        moment = int(time.time_ns()) if at is None else int(at)
        warnings: list[str] = []
        grid = [moment]
        evaluated = self._evaluate(node, grid, int(lookback), warnings)
        series_list = self._assemble(evaluated, grid, None, warnings)
        return QueryResult(
            expr=expr,
            start=moment,
            end=moment,
            step=None,
            series=series_list,
            warnings=warnings,
        )
