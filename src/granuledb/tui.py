"""Live ``curses`` dashboard for a GranuleDB store.

One screen, five regions::

    header   wordmark, store path, and a right-aligned live status strip
    chart    braille plot of the selected expression over a rolling window
    spark    one-line sparkline built from the same samples
    table    scrolling series table: name, points, last value, age
    status   key hints and the current window

``curses`` is imported lazily inside :func:`run`, so this module imports on every
platform even where the module is missing; a missing terminal library becomes a
:class:`~granuledb.errors.GranuleError` that ``granule`` renders as a normal error.
The screen is always restored through a ``finally`` block, and ``KeyboardInterrupt``
(including Ctrl-C) exits cleanly with status 0.

Refreshing never sleeps: ``stdscr.timeout(refresh_s * 1000)`` bounds ``getch()``, and a
timeout return of ``-1`` is the tick that re-reads the store. The store is opened
read-only so another process may keep appending; every tick calls ``Store.refresh()``
to pick up new records, which is what makes external appends appear live.

Geometry and text helpers (:func:`window_for_preset`, :func:`scale_window`,
:func:`layout`, :func:`status_strip`, :func:`fit_header`, ...) are pure functions and
are unit tested without a terminal.
"""

from __future__ import annotations

import math
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .errors import GranuleError
from .term import (
    braille_plot,
    fmt_value,
    human_bytes,
    human_duration,
    human_si,
    render_table,
    sparkline,
    visible_width,
)

__all__ = [
    "DEFAULT_REFRESH_S",
    "DEFAULT_WINDOW_NS",
    "MAX_WINDOW_NS",
    "MIN_COLS",
    "MIN_ROWS",
    "MIN_WINDOW_NS",
    "PRESETS",
    "age_text",
    "clip_cells",
    "compact_line",
    "downsample",
    "ellipsize",
    "fit_header",
    "fit_line",
    "format_window",
    "layout",
    "resolve_expression",
    "run",
    "scale_window",
    "series_row",
    "split_gutter",
    "status_hints",
    "status_strip",
    "table_window",
    "window_for_preset",
]

# --- time -------------------------------------------------------------------

SECOND = 1_000_000_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR

#: Window presets bound to the ``1``..``5`` keys: 5m, 15m, 1h, 6h, 24h.
PRESETS: Dict[str, int] = {
    "1": 5 * MINUTE,
    "2": 15 * MINUTE,
    "3": HOUR,
    "4": 6 * HOUR,
    "5": 24 * HOUR,
}

#: Smallest and largest window reachable with ``+`` / ``-``.
MIN_WINDOW_NS = 30 * SECOND
MAX_WINDOW_NS = 30 * DAY

#: Window the dashboard opens with (preset ``1``, five minutes).
DEFAULT_WINDOW_NS = PRESETS["1"]

#: Auto-refresh cadence used when the caller does not pass ``refresh_s``.
DEFAULT_REFRESH_S = 1.0

#: Below either limit the dashboard collapses to its compact one-line mode.
MIN_COLS = 60
MIN_ROWS = 16

#: ``+`` scales a window by 3/2 and ``-`` by 2/3.
GROW_NUM = 3
GROW_DEN = 2

#: Samples above this estimate are read through the query engine on a fixed grid.
_DIRECT_READ_LIMIT = 20_000

#: Points kept after downsampling (about two per braille x-cell on a wide screen).
_SAMPLE_BUDGET = 4_000
_CHART_CHROME = 10  # left margin + 8-cell y gutter + the │ separator

# --- glyphs -----------------------------------------------------------------
# Spelled as escapes so the source stays plain ASCII while the UI stays Unicode.
_DOT = "\u00b7"  # separator between status fields
_MINUS = "\u2212"  # true minus sign in the key hints
_SEPARATOR = " %s " % _DOT
_MARKER = "\u25b8"  # pointer drawn beside the selected series
_WARN = "\u26a0"  # prefix for an error line
_ELLIPSIS = "\u2026"  # truncation marker
_DASH = "\u2014"  # placeholder for a missing value
_UP = "\u2191"
_DOWN = "\u2193"
_RULE = "\u2500"  # table header underline
_ASCILLY = "\u2502"  # plot gutter edge
_WORDMARK = "GranuleDB"

_KEY_HINTS = "q quit{sep}r refresh{sep}+/{minus} window{sep}1..5 preset{sep}TAB next series"
_KEY_HINTS_COMPACT = "q quit{sep}r refresh{sep}+/{minus} win{sep}1..5{sep}TAB series"
_KEY_HINTS_TINY = "q quit{sep}r refresh"

_CURSES_MESSAGE = (
    "the live dashboard needs the 'curses' module, which this Python build does not "
    "provide.\n"
    "  Windows:   pip install windows-curses\n"
    "  elsewhere: use a Python build linked against ncurses\n"
    "Without it, `granule chart PATH EXPR` draws a static plot and "
    "`granule tail PATH EXPR` follows new samples."
)

_BACKGROUND = -1


# --- pure helpers: window ----------------------------------------------------


def window_for_preset(key: str) -> int:
    """Return the window in nanoseconds for preset key ``"1"``..``"5"``.

    ``1`` is 5m, ``2`` 15m, ``3`` 1h, ``4`` 6h and ``5`` 24h. Any other key raises
    :class:`~granuledb.errors.GranuleError`.
    """
    text = str(key)
    try:
        return PRESETS[text]
    except KeyError:
        raise GranuleError(
            "unknown window preset %r: use 1..5 (%s)"
            % (
                text,
                ", ".join(
                    "%s=%s" % (key_, format_window(value)) for key_, value in PRESETS.items()
                ),
            )
        ) from None


def scale_window(current_ns: int, direction: int) -> int:
    """Zoom a window by 1.5x (``direction > 0``) or 0.67x (``direction < 0``).

    The result is clamped to ``[MIN_WINDOW_NS, MAX_WINDOW_NS]`` and a ``direction``
    of ``0`` only clamps. Integer arithmetic keeps the helper exact and repeatable.
    """
    current = int(current_ns)
    if direction > 0:
        current = current * GROW_NUM // GROW_DEN
    elif direction < 0:
        current = current * GROW_DEN // GROW_NUM
    if current < MIN_WINDOW_NS:
        return MIN_WINDOW_NS
    if current > MAX_WINDOW_NS:
        return MAX_WINDOW_NS
    return current


def _scaled(value: int, unit: int, suffix: str) -> str:
    """Render ``value / unit`` with at most one decimal, plus ``suffix``."""
    if value % unit == 0:
        return "%d%s" % (value // unit, suffix)
    text = "%.1f" % (value / unit)
    return text.rstrip("0").rstrip(".") + suffix


def format_window(ns: int) -> str:
    """Render a window compactly: ``30s``, ``7.5m``, ``1h``, ``6h``, ``24h``, ``30d``."""
    value = int(ns)
    if value <= 0:
        return "0s"
    if value < SECOND:
        return "%dms" % max(1, value // 1_000_000)
    if value < MINUTE:
        return _scaled(value, SECOND, "s")
    if value < HOUR:
        return _scaled(value, MINUTE, "m")
    if value < 2 * DAY:
        return _scaled(value, HOUR, "h")
    return _scaled(value, DAY, "d")


# --- pure helpers: geometry --------------------------------------------------


def layout(rows: int, cols: int) -> Dict[str, int]:
    """Split a terminal into dashboard regions.

    Returns the row count of each region: ``header``, ``chart``, ``spark``,
    ``table`` and ``status``. In the full layout the five sum to ``rows``; the chart
    takes roughly 55% of the space left by the three fixed lines and the table gets
    the rest. Below ``60x16`` the dashboard collapses to a single line, reported as
    ``header == 0`` with every other region empty.
    """
    total_rows = max(1, int(rows))
    total_cols = max(1, int(cols))
    if total_rows < MIN_ROWS or total_cols < MIN_COLS:
        return {"header": 0, "chart": 0, "spark": 0, "table": 0, "status": 1}
    available = total_rows - 3  # header + spark + status
    chart = int(available * 55 // 100)
    chart = max(3, min(chart, available - 4))
    return {
        "header": 1,
        "chart": chart,
        "spark": 1,
        "table": available - chart,
        "status": 1,
    }


def table_window(total: int, cells: int, offset: int, selected: int) -> Tuple[int, int, int]:
    """Clamp a scrolling table view.

    Returns ``(offset, visible, hidden)``: the first series row to draw, how many
    rows fit in ``cells``, and how many series are scrolled out of view. The offset
    is nudged so that ``selected`` stays visible.
    """
    count = max(0, int(total))
    capacity = max(0, int(cells))
    if capacity == 0 or count == 0:
        return 0, 0, count
    capacity = min(capacity, count)
    start = max(0, min(int(offset), count - capacity))
    cursor = max(0, min(int(selected), count - 1))
    if cursor < start:
        start = cursor
    elif cursor >= start + capacity:
        start = cursor - capacity + 1
    start = max(0, min(start, count - capacity))
    return start, capacity, count - capacity


# --- pure helpers: text ------------------------------------------------------


def clip_cells(text: str, width: int) -> str:
    """Cut ``text`` to at most ``width`` display cells, never splitting a wide glyph."""
    limit = int(width)
    if limit <= 0:
        return ""
    if visible_width(text) <= limit:
        return text
    out: List[str] = []
    used = 0
    for char in text:
        cell = visible_width(char)
        if used + cell > limit:
            break
        out.append(char)
        used += cell
    return "".join(out)


def ellipsize(text: str, width: int) -> str:
    """Clip ``text`` to ``width`` cells, marking the cut with an ellipsis."""
    limit = int(width)
    if limit <= 0:
        return ""
    if visible_width(text) <= limit:
        return text
    if limit == 1:
        return _ELLIPSIS
    return clip_cells(text, limit - 1) + _ELLIPSIS


def fit_line(cols: int, left: str, right: str) -> Tuple[str, str]:
    """Lay out one row: ``left`` first, ``right`` flush right, both shrunk to fit."""
    width = int(cols)
    if width <= 0:
        return "", ""
    if not right:
        return ellipsize(left, width), ""
    if not left:
        return "", ellipsize(right, width)
    if visible_width(left) + 2 + visible_width(right) <= width:
        return left, right
    spare = width - 2
    right_budget = min(visible_width(right), max(0, spare // 2))
    left_budget = spare - right_budget
    if left_budget <= 0:
        return "", ellipsize(right, width)
    shrunk_right = ellipsize(right, right_budget) if right_budget else ""
    return ellipsize(left, left_budget), shrunk_right


def _basename(path: str) -> str:
    """Last component of a path, accepting both ``/`` and ``\\`` separators."""
    text = str(path).rstrip("/\\")
    name = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return name or text


def _tail_cells(text: str, width: int) -> str:
    """Keep the rightmost ``width`` display cells of ``text``."""
    limit = int(width)
    if limit <= 0:
        return ""
    if visible_width(text) <= limit:
        return text
    kept: List[str] = []
    used = 0
    for char in reversed(text):
        cell = visible_width(char)
        if used + cell > limit:
            break
        kept.append(char)
        used += cell
    return "".join(reversed(kept))


def fit_header(cols: int, wordmark: str, path: str, status: str) -> Tuple[str, str]:
    """Lay out the header bar and return ``(left, right)``.

    Preference order: wordmark + full path + status, then the path's basename, then
    the wordmark + status alone. Only when the status cannot sit beside the wordmark
    is it trimmed from the left, so the freshest numbers survive on narrow screens.
    """
    width = int(cols)
    if width <= 0:
        return "", ""
    gap = 2
    if path:
        full = "%s%s%s" % (wordmark, " " * gap, path)
        if visible_width(full) + gap + visible_width(status) <= width:
            return full, status
        base = _basename(path)
        short = "%s%s%s" % (wordmark, " " * gap, base)
        if base != path and visible_width(short) + gap + visible_width(status) <= width:
            return short, status
    room = width - visible_width(wordmark) - gap
    if room <= 0:
        return clip_cells(wordmark, width), ""
    if visible_width(status) <= room:
        return wordmark, status
    return wordmark, _tail_cells(status, room)


def split_gutter(line: str) -> Tuple[str, str]:
    """Split a chart line into its y-label gutter and the plot body.

    The gutter keeps its trailing vertical bar so the axis edge stays drawn; a line
    without a bar (pure axis labels, blank rows) is returned whole as the body.
    """
    for index, char in enumerate(line):
        if char in (_ASCILLY, "|"):
            return line[: index + 1], line[index + 1 :]
    return "", line


def _has_braille(text: str) -> bool:
    """True when ``text`` contains at least one drawn braille dot."""
    return any("\u2801" <= char <= "\u28ff" for char in text)


def _ascii_fallback(text: str) -> str:
    """Transliterate the UI glyphs for terminals that refuse non-ASCII output."""
    table = {
        _DOT: ".",
        _MINUS: "-",
        _MARKER: ">",
        _WARN: "!",
        _ELLIPSIS: ".",
        _DASH: "-",
        _UP: "^",
        _DOWN: "v",
        _RULE: "-",
        _ASCILLY: "|",
    }
    out: List[str] = []
    for char in text:
        if char in table:
            out.append(table[char])
        elif "\u2580" <= char <= "\u28ff":
            out.append(" " if char in ("\u2580", "\u2800") else "#")
        elif ord(char) > 127:
            out.append("?")
        else:
            out.append(char)
    return "".join(out)


# --- pure helpers: data ------------------------------------------------------


def _count(value: int) -> str:
    """Format a count: plain below 1000, compact above (``1.2M``)."""
    number = int(value)
    if number < 1000:
        return str(number)
    return human_si(number)


def age_text(now_ns: int, ts: Optional[int]) -> str:
    """Human age of the newest sample: ``now``, ``48s``, ``2m30s``, ``3d``.

    A series with no samples, or one whose newest sample is in the future (clock
    skew), reads as a dash or ``now`` respectively.
    """
    if ts is None:
        return _DASH
    delta = int(now_ns) - int(ts)
    if delta < SECOND:
        return "now"
    return human_duration(float(delta))


def series_row(meta: Any, now_ns: int, last_value: Optional[float]) -> Tuple[str, str, str, str]:
    """Build one series-table row: ``(name, points, last value, age)``."""
    value = _DASH if last_value is None else fmt_value(float(last_value))
    return (
        str(getattr(meta, "name", "")),
        _count(int(getattr(meta, "points", 0))),
        value,
        age_text(now_ns, getattr(meta, "max_ts", None)),
    )


def resolve_expression(series: Sequence[Any], expr: Optional[str]) -> Optional[str]:
    """Pick the expression to plot.

    An explicit ``expr`` wins (a selector or a full expression). Otherwise the series
    with the most points is used, with its canonical name (``metric{k="v"}``) as the
    expression; ties break on the name so the choice is stable.
    """
    if expr is not None:
        text = str(expr).strip()
        if text:
            return text
    best_name: Optional[str] = None
    best_key: Optional[Tuple[int, str]] = None
    for meta in series:
        name = str(getattr(meta, "name", ""))
        key = (int(getattr(meta, "points", 0)), name)
        if best_key is None or key > best_key:
            best_key = key
            best_name = name
    return best_name


def downsample(
    xs: Sequence[float], ys: Sequence[float], limit: int
) -> Tuple[List[float], List[float]]:
    """Reduce samples to at most ``limit`` bucket means, dropping non-finite values."""
    count = min(len(xs), len(ys))
    bound = int(limit)
    if count <= 0 or bound <= 0:
        return [], []
    if count <= bound:
        kept_x: List[float] = []
        kept_y: List[float] = []
        for index in range(count):
            value = float(ys[index])
            if not math.isfinite(value):
                continue
            kept_x.append(float(xs[index]))
            kept_y.append(value)
        return kept_x, kept_y
    out_x: List[float] = []
    out_y: List[float] = []
    for index in range(bound):
        low = index * count // bound
        high = max(low + 1, (index + 1) * count // bound)
        total = 0.0
        used = 0
        for position in range(low, high):
            value = float(ys[position])
            if not math.isfinite(value):
                continue
            total += value
            used += 1
        if used == 0:
            continue
        out_x.append(float(xs[low]))
        out_y.append(total / used)
    return out_x, out_y


# --- pure helpers: status text ----------------------------------------------


def status_strip(series: int, points: int, size_bytes: int, point_rate: float) -> str:
    """Header status strip: ``12 series · 1.2M pts · 48 MiB · 3.4k pt/s``."""
    return _SEPARATOR.join(
        (
            "%s series" % _count(series),
            "%s pts" % _count(points),
            human_bytes(float(size_bytes)),
            "%s pt/s" % human_si(float(point_rate)),
        )
    )


def status_hints(cols: int) -> str:
    """Key hints that fit ``cols`` display cells, fullest form first."""
    width = int(cols)
    if width <= 0:
        return ""
    for template in (_KEY_HINTS, _KEY_HINTS_COMPACT, _KEY_HINTS_TINY):
        text = template.format(sep=_SEPARATOR, minus=_MINUS)
        if visible_width(text) <= width:
            return text
    return clip_cells(_KEY_HINTS_TINY.format(sep=_SEPARATOR, minus=_MINUS), width)


def compact_line(cols: int, path: str, status: str) -> str:
    """Single-line summary drawn when the terminal is too small for the full layout."""
    base = _basename(os.fspath(path))
    separator = _SEPARATOR
    width = int(cols)
    candidates = (
        "%s  %s%s%s%sq quit" % (_WORDMARK, base, separator, status, separator),
        "%s%s%s%sq quit" % (_WORDMARK, separator, status, separator),
    )
    for text in candidates:
        if visible_width(text) <= width:
            return text
    room = width - visible_width(_WORDMARK) - visible_width(separator)
    if room > 0 and status:
        return _WORDMARK + separator + _tail_cells(status, room)
    for text in (_WORDMARK + separator + "q quit", _WORDMARK):
        if visible_width(text) <= width:
            return text
    return clip_cells(_WORDMARK, width)


# --- state -------------------------------------------------------------------


class _DashState:
    """Everything one dashboard frame needs, refreshed once per tick."""

    def __init__(self, path: str, expr: Optional[str], window_ns: int, refresh_s: float) -> None:
        self.path = path
        self.expr = expr
        self.window_ns = int(window_ns)
        self.refresh_s = float(refresh_s)
        # live data
        self.metas: List[Any] = []
        self.status = status_strip(0, 0, 0, 0.0)
        self.rate = 0.0
        self.last_points: Optional[int] = None
        self.last_clock: Optional[float] = None
        self.plot_expr: Optional[str] = None
        self.pinned: Optional[str] = None
        self.xs: List[float] = []
        self.ys: List[float] = []
        self.last_value: Optional[float] = None
        self.error: Optional[str] = None
        # table
        self.selected = 0
        self.selected_name: Optional[str] = None
        self.offset = 0
        self.page = 5
        self.last_cache: Dict[str, Tuple[Optional[int], Optional[float]]] = {}


# --- data gathering ----------------------------------------------------------


def _read_last(store: Any, meta: Any) -> Optional[float]:
    """Read the newest sample of one series, or ``None`` when it cannot be read."""
    newest = getattr(meta, "max_ts", None)
    if not getattr(meta, "points", 0) or newest is None:
        return None
    try:
        samples = list(store.read(meta.name, start=int(newest), end=int(newest) + 1))
    except Exception:  # a locked or half-written record must not kill the frame
        return None
    return float(samples[-1][1]) if samples else None


def _last_value(state: _DashState, store: Any, meta: Any) -> Optional[float]:
    """Cached :func:`_read_last`: a series only costs a read when its newest ts moved."""
    name = str(getattr(meta, "name", ""))
    newest = getattr(meta, "max_ts", None)
    cached = state.last_cache.get(name)
    if cached is not None and cached[0] == newest:
        return cached[1]
    value = _read_last(store, meta)
    state.last_cache[name] = (newest, value)
    return value


def _prune_cache(state: _DashState) -> None:
    """Drop cached last values for series that are gone."""
    names = {str(getattr(meta, "name", "")) for meta in state.metas}
    if len(state.last_cache) <= len(names) + 8:
        return
    for name in [name for name in state.last_cache if name not in names]:
        state.last_cache.pop(name, None)


def _direct_read_ok(meta: Any, window_ns: int) -> bool:
    """True when reading the raw window costs few enough samples to stay smooth.

    A dense series over a 24h window would otherwise push a million rows through the
    UI thread on every tick; those go through the query engine on a fixed grid instead.
    """
    points = int(getattr(meta, "points", 0) or 0)
    if points <= _DIRECT_READ_LIMIT:
        return True
    low = getattr(meta, "min_ts", None)
    high = getattr(meta, "max_ts", None)
    if low is None or high is None or int(high) <= int(low):
        return False
    covered = int(window_ns) * points // max(1, int(high) - int(low))
    return covered <= _DIRECT_READ_LIMIT


def _gather(
    store: Any, metas: Sequence[Any], expr: str, start: int, end: int
) -> Tuple[str, List[float], List[float]]:
    """Collect ``(label, xs_ns, ys)`` for ``expr`` over the half-open ``[start, end)``.

    A plain series name with a manageable sample count is read straight from the
    store (exact samples); anything else is evaluated by the query engine and the
    largest resulting series is plotted.
    """
    span = max(SECOND, int(end) - int(start))
    for meta in metas:
        if meta.name == expr and _direct_read_ok(meta, span):
            samples = list(store.read(expr, start=int(start), end=int(end)))
            return (
                expr,
                [float(ts) for ts, _ in samples],
                [float(value) for _, value in samples],
            )
    from .query import Query  # imported late: keeps the module light and avoids a cycle

    step = max(SECOND, span // 500)
    result = Query(store).query(expr, start=int(start), end=int(end), step=step)
    best = None
    for series in result.series:
        if not series.points:
            continue
        if best is None or len(series.points) > len(best.points):
            best = series
    if best is None:
        return expr, [], []
    # An aggregation without a group-by comes back with an empty label set ("{}"),
    # which reads as noise in the caption; the expression itself is clearer.
    label = str(getattr(best, "name", "") or "")
    if not label or label == "{}":
        label = expr
    return (
        label,
        [float(point.ts) for point in best.points],
        [float(point.value) for point in best.points],
    )


def _refresh(state: _DashState, store: Any) -> None:
    """Re-read the store and recompute the plotted samples. Never raises."""
    now = time.time_ns()
    clock = time.monotonic()
    error: Optional[str] = None
    metas: List[Any] = []
    stats = None
    try:
        store.refresh()
        metas = list(store.series())
        try:
            stats = store.stats()
        except GranuleError as exc:
            error = str(exc)
    except GranuleError as exc:
        error = str(exc)
    except Exception as exc:  # a replaced or unreadable file must not kill the UI
        error = "%s: %s" % (type(exc).__name__, exc)

    points = getattr(stats, "points", None)
    if points is None:
        points = sum(int(getattr(meta, "points", 0)) for meta in metas)
    if state.last_points is not None and state.last_clock is not None:
        elapsed = clock - state.last_clock
        if elapsed > 1e-9:
            sample = (int(points) - state.last_points) / elapsed
            if sample < 0.0:
                sample = 0.0
            state.rate = 0.6 * state.rate + 0.4 * sample
    state.last_points = int(points)
    state.last_clock = clock

    series_count = getattr(stats, "series_count", None)
    if series_count is None:
        series_count = len(metas)
    state.status = status_strip(
        int(series_count), int(points), int(getattr(stats, "size_bytes", 0)), state.rate
    )
    state.metas = metas
    _prune_cache(state)

    names = [str(meta.name) for meta in metas]
    if state.selected_name in names:
        state.selected = names.index(state.selected_name)
    elif names:
        state.selected = max(0, min(state.selected, len(names) - 1))
    else:
        state.selected = 0
    state.selected_name = names[state.selected] if names else None

    state.xs = []
    state.ys = []
    state.last_value = None
    state.plot_expr = resolve_expression(metas, state.pinned or state.expr)
    state.error = error
    if error is not None or state.plot_expr is None:
        return
    try:
        _label, xs, ys = _gather(store, metas, state.plot_expr, now - state.window_ns, now)
    except GranuleError as exc:
        state.error = str(exc)
        return
    bounded_x, bounded_y = downsample(xs, ys, _SAMPLE_BUDGET)
    state.xs = bounded_x
    state.ys = bounded_y
    state.last_value = bounded_y[-1] if bounded_y else None


# --- palette -----------------------------------------------------------------


class _Palette:
    """Curses attributes for the dashboard, with a monochrome fallback."""

    def __init__(self, curses_mod: Any) -> None:
        self.curses = curses_mod
        self.colour = False
        self._attrs: Dict[str, int] = {}
        self._build()

    def attr(self, name: str) -> int:
        """Return the curses attribute for a named role (``0`` when unknown)."""
        return self._attrs.get(name, 0)

    def _build(self) -> None:
        c = self.curses
        bold = int(getattr(c, "A_BOLD", 0))
        dim = int(getattr(c, "A_DIM", 0))
        reverse = int(getattr(c, "A_REVERSE", 0))
        self._attrs = {
            "brand": bold,
            "accent": bold,
            "muted": dim,
            "warn": bold | reverse,
            "sel": reverse,
            "spark_low": dim,
            "spark_mid": bold,
            "spark_high": bold,
            "spark_top": bold | reverse,
        }
        try:
            if not c.has_colors():
                return
            c.start_color()
            background = _BACKGROUND
            try:
                c.use_default_colors()
            except Exception:
                background = int(getattr(c, "COLOR_BLACK", 0))
            for role, index, colour, extra in (
                ("brand", 1, "COLOR_GREEN", bold),
                ("accent", 2, "COLOR_CYAN", bold),
                ("muted", 7, "COLOR_BLACK", 0),
                ("warn", 3, "COLOR_RED", bold),
                ("spark_high", 4, "COLOR_CYAN", bold),
                ("spark_top", 5, "COLOR_WHITE", bold),
            ):
                try:
                    c.init_pair(index, int(getattr(c, colour, 0)), background)
                except Exception:
                    continue
                self._attrs[role] = int(c.color_pair(index)) | extra
            try:
                c.init_pair(6, int(getattr(c, "COLOR_BLACK", 0)), int(getattr(c, "COLOR_CYAN", 0)))
                self._attrs["sel"] = int(c.color_pair(6))
            except Exception:
                pass
            if self._attrs.get("muted") == 0:
                self._attrs["muted"] = dim  # colourless default background
            self._attrs["spark_mid"] = self._attrs.get("accent", 0)
            self.colour = bool(self._attrs.get("accent"))
        except Exception:  # a colourless or odd terminal keeps the mono fallback
            self._attrs["brand"] = bold
            self._attrs["accent"] = bold


# --- drawing -----------------------------------------------------------------


def _put(win: Any, y: int, x: int, text: str, attr: int = 0, limit: Optional[int] = None) -> int:
    """Write one clipped string; returns the cells consumed (never raises)."""
    if not text:
        return 0
    try:
        height, width = win.getmaxyx()
    except Exception:
        return 0
    if y < 0 or y >= height or x < 0 or x >= width:
        return 0
    room = width - x
    if y == height - 1:
        room -= 1  # writing the bottom-right cell raises without an insert
    if limit is not None:
        room = min(room, int(limit))
    clipped = clip_cells(text, room)
    if not clipped:
        return 0
    try:
        win.addstr(y, x, clipped, attr)
    except UnicodeEncodeError:
        try:
            win.addstr(y, x, _ascii_fallback(clipped), attr)
        except Exception:
            return 0
    except Exception:
        return 0
    return visible_width(clipped)


def _draw_status_strip(win: Any, y: int, x: int, text: str, palette: _Palette) -> None:
    """Draw ``a · b · c · d`` with dim separators and the last field accented."""
    parts = text.split(_SEPARATOR)
    cursor = x
    for index, part in enumerate(parts):
        if index:
            cursor += _put(win, y, cursor, _SEPARATOR, palette.attr("muted"))
        attr = palette.attr("accent") if index == len(parts) - 1 else 0
        cursor += _put(win, y, cursor, part, attr)


def _draw_header(win: Any, palette: _Palette, state: _DashState, cols: int) -> None:
    left, right = fit_header(cols, _WORDMARK, state.path, state.status)
    cursor = 1
    if left.startswith(_WORDMARK):
        cursor += _put(win, 0, cursor, _WORDMARK, palette.attr("brand"))
        rest = left[len(_WORDMARK) :]
        if rest:
            cursor += _put(win, 0, cursor, rest, palette.attr("muted"))
    elif left:
        cursor += _put(win, 0, cursor, left, palette.attr("muted"))
    if right:
        start = cols - 1 - visible_width(right)
        if start <= cursor:
            start = cursor + 1
        _draw_status_strip(win, 0, start, right, palette)


def _chart_right(state: _DashState) -> str:
    """Right-hand caption text for the chart row."""
    if state.error:
        return "%s %s" % (_WARN, state.error)
    if not state.ys:
        return ""
    last = _DASH if state.last_value is None else fmt_value(float(state.last_value))
    return _SEPARATOR.join(("%s pts" % _count(len(state.ys)), "last %s" % last))


def _draw_chart(
    win: Any, palette: _Palette, state: _DashState, top: int, height: int, cols: int
) -> None:
    if height <= 0:
        return
    caption_rows = 1 if height >= 5 else 0
    plot_rows = height - caption_rows
    if caption_rows:
        label = state.plot_expr or "no series yet"
        left, right = fit_line(max(1, cols - 2), label, _chart_right(state))
        cursor = 1 + _put(win, top, 1, left, palette.attr("accent"))
        if right:
            x = cols - 1 - visible_width(right)
            if x > cursor:
                attr = palette.attr("warn") if state.error else palette.attr("muted")
                _put(win, top, x, right, attr)
    body_top = top + caption_rows
    if not state.ys:
        message = state.error or "waiting for samples in the last %s" % format_window(
            state.window_ns
        )
        attr = palette.attr("warn") if state.error else palette.attr("muted")
        row = body_top + max(0, plot_rows // 2 - 1) if plot_rows >= 3 else body_top
        _put(win, row, 1, ellipsize(message, max(1, cols - 2)), attr)
        return
    # One cell of left margin plus the 8-cell label gutter and its bar: the plot
    # body then runs to the last usable column instead of leaving a dead margin.
    plot_width = max(20, cols - _CHART_CHROME)
    xs, ys = downsample(state.xs, state.ys, max(16, 2 * plot_width))
    if not ys:
        return
    base = xs[0]
    relative = [(float(value) - base) / SECOND for value in xs]
    block = braille_plot(
        relative,
        ys,
        width=plot_width,
        height=plot_rows,
        style="line",
        y_label=True,
        x_label=False,
    )
    for index, line in enumerate(str(block).splitlines()[:plot_rows]):
        row = body_top + index
        gutter, body = split_gutter(clip_cells(line, max(1, cols - 1)))
        cursor = 1
        if gutter:
            cursor += _put(win, row, 1, gutter, palette.attr("muted"))
        attr = palette.attr("accent") if _has_braille(body) else palette.attr("muted")
        _put(win, row, cursor, body, attr)


def _spark_attr(char: str, palette: _Palette) -> int:
    """Colour a sparkline glyph by the height it draws."""
    code = ord(char)
    if 0x2581 <= code <= 0x2588:  # ▁ .. █
        level = code - 0x2580  # 1..8
        bucket = min(3, level * 4 // 8)
        return palette.attr(("spark_low", "spark_mid", "spark_high", "spark_top")[bucket])
    if char.strip():
        return palette.attr("spark_mid")
    return palette.attr("muted")


def stretch(values: Sequence[float], width: int) -> List[float]:
    """Resample ``values`` to exactly ``width`` cells, keeping the shape intact.

    ``sparkline`` draws one glyph per sample, so a sparse series would only fill the
    left-hand corner of the strip; stretching spreads the same trend across the row.
    """
    target = int(width)
    if target <= 0 or not values:
        return []
    count = len(values)
    if count == target:
        return [float(value) for value in values]
    if count == 1:
        return [float(values[0])] * target
    out: List[float] = []
    for index in range(target):
        position = index * (count - 1) / float(target - 1)
        low = int(position)
        high = min(count - 1, low + 1)
        weight = position - low
        out.append(float(values[low]) * (1.0 - weight) + float(values[high]) * weight)
    return out


def _draw_spark(win: Any, palette: _Palette, state: _DashState, y: int, cols: int) -> None:
    if not state.ys:
        return
    width = max(1, cols - 2)
    values = downsample(state.xs, state.ys, width)[1]
    if not values:
        return
    text = clip_cells(sparkline(stretch(values, width)), width)
    cursor = 1
    for char in text:
        cursor += _put(win, y, cursor, char, _spark_attr(char, palette))


def _rule_index(lines: Sequence[str]) -> int:
    """Find the table header underline; ``-1`` when the table drew no rule."""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped and _RULE in stripped and set(stripped) <= set(_RULE + "- \u2550"):
            return index
    return -1


def _draw_table(
    win: Any,
    palette: _Palette,
    state: _DashState,
    store: Any,
    top: int,
    height: int,
    cols: int,
) -> None:
    if height <= 0:
        return
    metas = state.metas
    if not metas:
        hint = "no series yet %s try: granule write PATH --series m --point now=1" % _DASH
        _put(win, top, 1, ellipsize(hint, max(1, cols - 2)), palette.attr("muted"))
        return
    cells = max(0, height - 2)  # header + rule
    footer: Optional[str] = None
    if len(metas) > cells and height >= 6:
        cells -= 1  # one row for the scroll footer
    offset, visible, hidden = table_window(len(metas), cells, state.offset, state.selected)
    if hidden > 0:
        footer = "%s%s scroll %s%s%s more" % (
            _UP,
            _DOWN,
            _DOT,
            _count(hidden),
            _DOT,
        )
    state.offset = offset
    state.page = max(1, visible - 1)
    now = time.time_ns()
    rows: List[Tuple[str, str, str, str]] = []
    for index in range(offset, offset + visible):
        meta = metas[index]
        marker = "%s " % _MARKER if index == state.selected else "  "
        row = series_row(meta, now, _last_value(state, store, meta))
        rows.append((marker + row[0], row[1], row[2], row[3]))
    text = render_table(
        ("series", "points", "last", "age"),
        rows,
        align=("left", "right", "right", "right"),
        max_width=max(20, cols - 1),
        border="none",
        max_rows=max(1, visible),
        footer=footer,
    )
    lines = str(text).splitlines()
    rule = _rule_index(lines)
    data_start = rule + 1 if rule >= 0 else 0
    for index, line in enumerate(lines[:height]):
        if rule >= 0 and index < rule:
            attr = palette.attr("brand")
        elif index == rule:
            attr = palette.attr("muted")
        else:
            row_index = offset + (index - data_start)
            attr = palette.attr("sel") if row_index == state.selected else 0
        _put(win, top + index, 0, clip_cells(line, max(1, cols - 1)), attr)


def _draw_status(win: Any, palette: _Palette, state: _DashState, y: int, cols: int) -> None:
    used = 1 + _put(win, y, 1, status_hints(max(1, cols - 2)), palette.attr("muted"))
    right = _SEPARATOR.join(
        ("window %s" % format_window(state.window_ns), "refresh %gs" % state.refresh_s)
    )
    if used + 2 + visible_width(right) <= cols:
        _put(win, y, cols - 1 - visible_width(right), right, 0)


def _draw_compact(win: Any, palette: _Palette, state: _DashState, rows: int, cols: int) -> None:
    line = compact_line(cols, state.path, state.status)
    cursor = 1
    if line.startswith(_WORDMARK):
        cursor += _put(win, 0, cursor, _WORDMARK, palette.attr("brand"))
        _put(win, 0, cursor, line[len(_WORDMARK) :], palette.attr("muted"))
    elif line:
        _put(win, 0, 0, line, palette.attr("muted"))
    if state.error and rows >= 2:
        text = ellipsize("%s %s" % (_WARN, state.error), max(1, cols - 1))
        _put(win, 1, 0, text, palette.attr("warn"))


def _draw(win: Any, palette: _Palette, state: _DashState, store: Any) -> None:
    """Render one full frame."""
    rows, cols = win.getmaxyx()
    geometry = layout(rows, cols)
    win.erase()
    if not geometry["header"]:
        _draw_compact(win, palette, state, rows, cols)
    else:
        _draw_header(win, palette, state, cols)
        y = geometry["header"]
        _draw_chart(win, palette, state, y, geometry["chart"], cols)
        y += geometry["chart"]
        _draw_spark(win, palette, state, y, cols)
        y += geometry["spark"]
        _draw_table(win, palette, state, store, y, geometry["table"], cols)
        _draw_status(win, palette, state, rows - 1, cols)
    win.refresh()


# --- input -------------------------------------------------------------------


def _key_codes(curses_mod: Any) -> Dict[str, int]:
    """Collect the key codes the dashboard reacts to, with portable defaults."""
    return {
        "up": int(getattr(curses_mod, "KEY_UP", 259)),
        "down": int(getattr(curses_mod, "KEY_DOWN", 258)),
        "pgup": int(getattr(curses_mod, "KEY_PPAGE", 339)),
        "pgdn": int(getattr(curses_mod, "KEY_NPAGE", 338)),
        "home": int(getattr(curses_mod, "KEY_HOME", 262)),
        "end": int(getattr(curses_mod, "KEY_END", 360)),
        "enter": int(getattr(curses_mod, "KEY_ENTER", 343)),
        "resize": int(getattr(curses_mod, "KEY_RESIZE", 410)),
    }


def _move_selection(state: _DashState, delta: int) -> None:
    total = len(state.metas)
    if total == 0:
        return
    state.selected = max(0, min(total - 1, state.selected + delta))
    state.selected_name = str(state.metas[state.selected].name)


def _pin_selection(state: _DashState) -> None:
    """Plot the currently selected series (and keep plotting it)."""
    total = len(state.metas)
    if total == 0:
        return
    state.selected = max(0, min(total - 1, state.selected))
    state.pinned = str(state.metas[state.selected].name)
    state.selected_name = state.pinned


def _handle_key(ch: int, state: _DashState, keys: Dict[str, int]) -> bool:
    """Apply one key press; returns ``False`` when the dashboard should close."""
    if ch in (ord("q"), ord("Q"), 27):
        return False
    if ch in (ord("r"), ord("R"), ord("a"), ord("A")):
        if ch in (ord("a"), ord("A")):
            state.pinned = None
        return True
    if ch in (ord("+"), ord("=")):
        state.window_ns = scale_window(state.window_ns, 1)
        return True
    if ch in (ord("-"), ord("_")):
        state.window_ns = scale_window(state.window_ns, -1)
        return True
    if ord("1") <= ch <= ord("5"):
        state.window_ns = window_for_preset(chr(ch))
        return True
    if ch == 9:  # TAB plots the next series
        _move_selection(state, 1)
        _pin_selection(state)
        return True
    if ch in (10, 13, ord(" ")) or ch == keys["enter"]:
        _pin_selection(state)
        return True
    if ch in (keys["up"], ord("k")):
        _move_selection(state, -1)
    elif ch in (keys["down"], ord("j")):
        _move_selection(state, 1)
    elif ch == keys["pgup"]:
        _move_selection(state, -state.page)
    elif ch == keys["pgdn"]:
        _move_selection(state, state.page)
    elif ch in (keys["home"], ord("g")):
        _move_selection(state, -len(state.metas))
    elif ch in (keys["end"], ord("G")):
        _move_selection(state, len(state.metas))
    return True


def _key_needs_data(ch: int, keys: Dict[str, int]) -> bool:
    """True when a key changes what must be read from the store."""
    if ch in (
        ord("r"),
        ord("R"),
        ord("a"),
        ord("A"),
        ord("+"),
        ord("="),
        ord("-"),
        ord("_"),
        9,
        10,
        13,
    ):
        return True
    if ord("1") <= ch <= ord("5"):
        return True
    return ch == keys["enter"]


# --- terminal lifecycle ------------------------------------------------------


def _stdout_is_tty() -> bool:
    """True when stdout is an interactive terminal (never raises)."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _import_curses() -> Any:
    """Import ``curses`` lazily, translating its absence into a ``GranuleError``."""
    try:
        import curses
    except ImportError as exc:
        raise GranuleError(_CURSES_MESSAGE) from exc
    return curses


def _attempt(func: Callable[..., Any], *args: Any) -> Any:
    """Call ``func(*args)``, swallowing any failure (cleanup must never raise)."""
    try:
        return func(*args)
    except Exception:
        return None


def _open_store(path: str) -> Any:
    """Open the store read-only so another writer may keep appending."""
    from .storage import Store

    return Store.open(path, create=False, readonly=True)


def _restore_terminal(curses_mod: Any, stdscr: Any) -> None:
    """Undo every terminal mode change, in the same order as ``curses.wrapper``."""
    if stdscr is not None:
        _attempt(stdscr.keypad, False)
        _attempt(stdscr.timeout, 0)
    _attempt(curses_mod.echo)
    _attempt(curses_mod.nocbreak)
    _attempt(curses_mod.endwin)


def _loop(stdscr: Any, curses_mod: Any, palette: _Palette, state: _DashState, store: Any) -> int:
    """Run the auto-refreshing key loop until the user quits."""
    interval = max(0.05, float(state.refresh_s))
    keys = _key_codes(curses_mod)
    curses_error = getattr(curses_mod, "error", ())
    _attempt(stdscr.nodelay, False)  # a timeout, never a busy spin or sleep()
    _attempt(stdscr.timeout, int(interval * 1000))
    while True:
        try:
            ch = int(stdscr.getch())
        except KeyboardInterrupt:
            return 0
        except Exception:
            ch = -1
        if ch >= 0 and not _handle_key(ch, state, keys):
            return 0
        if ch < 0 or _key_needs_data(ch, keys):
            _refresh(state, store)
        if ch == keys["resize"]:
            # Older curses builds have no ``update_lines_cols``; the resize itself is
            # then handled by the next ``getmaxyx`` inside ``_draw``.
            update = getattr(curses_mod, "update_lines_cols", None)
            if update is not None:
                _attempt(update)
            _attempt(stdscr.clearok, True)
        try:
            _draw(stdscr, palette, state, store)
        except curses_error:
            continue  # the terminal changed under us; retry on the next tick


def _curses_session(curses_mod: Any, store: Any, state: _DashState) -> int:
    """Create the screen, run the loop, and always restore the terminal."""
    stdscr = None
    try:
        try:
            stdscr = curses_mod.initscr()
        except Exception as exc:
            raise GranuleError(
                "could not initialise the terminal for the dashboard (%s): is TERM set?" % exc
            ) from exc
        _attempt(curses_mod.noecho)
        _attempt(curses_mod.cbreak)
        _attempt(stdscr.keypad, True)
        _attempt(curses_mod.curs_set, 0)
        palette = _Palette(curses_mod)
        _refresh(state, store)
        _draw(stdscr, palette, state, store)
        return _loop(stdscr, curses_mod, palette, state, store)
    except KeyboardInterrupt:
        return 0
    finally:
        _restore_terminal(curses_mod, stdscr)


def run(
    path: "str | os.PathLike[str]",
    *,
    expr: Optional[str] = None,
    refresh_s: float = DEFAULT_REFRESH_S,
) -> int:
    """Run the live dashboard against ``path`` until the user quits.

    Returns ``0`` when the dashboard exits normally (``q``, ``Esc`` or Ctrl-C), and
    raises :class:`~granuledb.errors.GranuleError` when there is no interactive
    terminal, when ``curses`` is unavailable, or when the store cannot be opened.
    """
    target = os.fspath(path)
    if not _stdout_is_tty():
        raise GranuleError(
            "the live dashboard needs an interactive terminal: stdout is not a tty.\n"
            "`granule chart PATH EXPR` draws a static plot and "
            "`granule tail PATH EXPR` follows new samples instead."
        )
    try:
        interval = float(refresh_s)
    except (TypeError, ValueError) as exc:
        raise GranuleError(
            "refresh interval must be a number of seconds (got %r)" % (refresh_s,)
        ) from exc
    if not math.isfinite(interval) or interval <= 0:
        raise GranuleError(
            "refresh interval must be a positive number of seconds (got %r)" % (refresh_s,)
        )
    curses_mod = _import_curses()
    store = _open_store(target)
    state = _DashState(target, expr or None, DEFAULT_WINDOW_NS, interval)
    try:
        return _curses_session(curses_mod, store, state)
    finally:
        _attempt(store.close)


if __name__ == "__main__":  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m granuledb.tui", description="Live GranuleDB dashboard"
    )
    parser.add_argument("path", help="store file")
    parser.add_argument("--expr", default=None, help="expression to plot")
    parser.add_argument("--refresh", type=float, default=DEFAULT_REFRESH_S, help="seconds")
    options = parser.parse_args()
    try:
        raise SystemExit(run(options.path, expr=options.expr, refresh_s=options.refresh))
    except GranuleError as error:
        print("granule: %s" % error, file=sys.stderr)
        raise SystemExit(2) from error
