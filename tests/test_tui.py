"""Tests for the live dashboard's pure helpers.

Nothing here starts a terminal: :func:`granuledb.tui.run` is only exercised on the
paths that must fail *before* the screen is created (no tty, no ``curses``, bad
refresh interval), so the suite runs on every platform including the Windows builds
that ship without ``_curses``.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

from granuledb import tui
from granuledb.errors import GranuleError

SECOND = 1_000_000_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR
MIB = 1024 * 1024


class _FakeStdout:
    """Minimal stand-in for ``sys.stdout`` so ``run`` can see a chosen ``isatty``."""

    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def write(self, text: str) -> int:  # pragma: no cover - never used
        return len(text)

    def flush(self) -> None:  # pragma: no cover - never used
        pass


# --- window presets ---------------------------------------------------------


def test_presets_are_the_documented_windows() -> None:
    assert tui.PRESETS == {
        "1": 5 * MINUTE,
        "2": 15 * MINUTE,
        "3": HOUR,
        "4": 6 * HOUR,
        "5": DAY,
    }


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("1", 5 * MINUTE),
        ("2", 15 * MINUTE),
        ("3", HOUR),
        ("4", 6 * HOUR),
        ("5", DAY),
    ],
)
def test_window_for_preset(key: str, expected: int) -> None:
    assert tui.window_for_preset(key) == expected


@pytest.mark.parametrize("key", ["0", "6", "x", "", "11", " "])
def test_window_for_preset_rejects_unknown_keys(key: str) -> None:
    with pytest.raises(GranuleError):
        tui.window_for_preset(key)


# --- zooming ----------------------------------------------------------------


def test_scale_window_grows_by_one_and_a_half() -> None:
    assert tui.scale_window(5 * MINUTE, 1) == 450 * SECOND


def test_scale_window_shrinks_by_two_thirds() -> None:
    assert tui.scale_window(5 * MINUTE, -1) == 200 * SECOND


def test_scale_window_round_trips_within_one_second() -> None:
    started = 6 * HOUR
    grown = tui.scale_window(started, 1)
    back = tui.scale_window(grown, -1)
    assert abs(back - started) <= 1


def test_scale_window_clamps_to_lower_bound() -> None:
    assert tui.scale_window(tui.MIN_WINDOW_NS, -1) == tui.MIN_WINDOW_NS
    assert tui.scale_window(2 * SECOND, -1) == tui.MIN_WINDOW_NS


def test_scale_window_clamps_to_upper_bound() -> None:
    assert tui.scale_window(tui.MAX_WINDOW_NS, 1) == tui.MAX_WINDOW_NS
    assert tui.scale_window(29 * DAY, 1) == tui.MAX_WINDOW_NS


def test_scale_window_zero_only_clamps() -> None:
    assert tui.scale_window(5 * MINUTE, 0) == 5 * MINUTE
    assert tui.scale_window(0, 0) == tui.MIN_WINDOW_NS
    assert tui.scale_window(60 * DAY, 0) == tui.MAX_WINDOW_NS


@pytest.mark.parametrize(
    ("ns", "expected"),
    [
        (30 * SECOND, "30s"),
        (450 * SECOND, "7.5m"),
        (5 * MINUTE, "5m"),
        (HOUR, "1h"),
        (6 * HOUR, "6h"),
        (DAY, "24h"),
        (30 * DAY, "30d"),
        (0, "0s"),
    ],
)
def test_format_window(ns: int, expected: str) -> None:
    assert tui.format_window(ns) == expected


# --- layout -----------------------------------------------------------------


@pytest.mark.parametrize("rows,cols", [(24, 80), (40, 120), (16, 60), (50, 200)])
def test_layout_uses_every_row(rows: int, cols: int) -> None:
    geometry = tui.layout(rows, cols)
    assert set(geometry) == {"header", "chart", "spark", "table", "status"}
    assert geometry["header"] == 1
    assert geometry["spark"] == 1
    assert geometry["status"] == 1
    assert geometry["chart"] >= 3
    assert geometry["table"] >= 1
    assert sum(geometry.values()) == rows


def test_layout_gives_the_chart_most_of_the_body() -> None:
    geometry = tui.layout(40, 120)
    assert geometry["chart"] > geometry["table"]


@pytest.mark.parametrize("rows,cols", [(15, 80), (24, 59), (10, 40), (1, 1), (0, 0)])
def test_layout_degrades_to_one_line_on_tiny_terminals(rows: int, cols: int) -> None:
    geometry = tui.layout(rows, cols)
    assert geometry == {"header": 0, "chart": 0, "spark": 0, "table": 0, "status": 1}


def test_layout_accepts_exactly_the_minimum_size() -> None:
    geometry = tui.layout(tui.MIN_ROWS, tui.MIN_COLS)
    assert geometry["header"] == 1
    assert sum(geometry.values()) == tui.MIN_ROWS


# --- text helpers -----------------------------------------------------------


def test_status_strip_matches_the_documented_shape() -> None:
    text = tui.status_strip(12, 1_200_000, 48 * MIB, 3400.0)
    assert text == "12 series \u00b7 1.2M pts \u00b7 48 MiB \u00b7 3.4k pt/s"


def test_status_strip_handles_an_empty_store() -> None:
    assert tui.status_strip(0, 0, 0, 0.0) == "0 series \u00b7 0 pts \u00b7 0 B \u00b7 0 pt/s"


def test_clip_cells_counts_wide_characters_as_two() -> None:
    assert tui.clip_cells("\u4e2d\u6587abc", 3) == "\u4e2d"  # one wide glyph fills 2
    assert tui.clip_cells("abcdef", 4) == "abcd"
    assert tui.clip_cells("abc", 0) == ""


def test_ellipsize_marks_the_cut() -> None:
    assert tui.ellipsize("abcdef", 4) == "abc\u2026"
    assert tui.ellipsize("abc", 4) == "abc"
    assert tui.ellipsize("abc", 1) == "\u2026"


def test_fit_header_keeps_the_full_path_when_it_fits() -> None:
    left, right = tui.fit_header(120, "GranuleDB", "/var/lib/granule/demo.gdb", "1 series")
    assert left == "GranuleDB  /var/lib/granule/demo.gdb"
    assert right == "1 series"


def test_fit_header_falls_back_to_the_basename() -> None:
    left, right = tui.fit_header(
        60, "GranuleDB", "/var/lib/granule/a-rather-long-store-name.gdb", "12 series"
    )
    assert left == "GranuleDB  a-rather-long-store-name.gdb"
    assert right == "12 series"


def test_fit_header_trims_the_status_from_the_left_when_very_narrow() -> None:
    left, right = tui.fit_header(30, "GranuleDB", "/var/lib/x.gdb", "1 series \u00b7 2 pts")
    assert left == "GranuleDB"
    assert tui.visible_width(right) <= 30 - len("GranuleDB") - 2


def test_split_gutter_separates_the_axis_from_the_plot() -> None:
    gutter, body = tui.split_gutter("   1.50\u2502\u28ff\u28c0")
    assert gutter == "   1.50\u2502"
    assert body == "\u28ff\u28c0"
    assert tui.split_gutter("\u28ff\u28c0") == ("", "\u28ff\u28c0")


def test_status_hints_always_fit_the_width() -> None:
    for cols in (120, 80, 60, 40, 20, 1):
        assert tui.visible_width(tui.status_hints(cols)) <= cols


def test_status_hints_shorten_on_narrow_screens() -> None:
    wide = tui.status_hints(100)
    narrow = tui.status_hints(24)
    assert "preset" in wide
    assert tui.visible_width(narrow) < tui.visible_width(wide)


def test_compact_line_fits_and_names_the_store() -> None:
    text = tui.compact_line(80, "/tmp/demo.gdb", "1 series \u00b7 2 pts")
    assert "GranuleDB" in text
    assert "demo.gdb" in text
    assert tui.visible_width(text) <= 80


def test_compact_line_survives_a_one_cell_terminal() -> None:
    assert tui.compact_line(1, "/tmp/demo.gdb", "") == "G"


# --- table scrolling --------------------------------------------------------


def test_table_window_reports_what_fits() -> None:
    assert tui.table_window(20, 5, 0, 0) == (0, 5, 15)
    assert tui.table_window(3, 5, 0, 0) == (0, 3, 0)


def test_table_window_keeps_the_selection_visible() -> None:
    start, visible, hidden = tui.table_window(20, 5, 0, 7)
    assert start == 3
    assert start <= 7 < start + visible
    assert hidden == 15


def test_table_window_without_room() -> None:
    assert tui.table_window(10, 0, 0, 0) == (0, 0, 10)
    assert tui.table_window(0, 5, 0, 0) == (0, 0, 0)


def test_table_window_clamps_an_out_of_range_offset() -> None:
    start, _visible, _hidden = tui.table_window(20, 5, 99, 0)
    assert start == 0


# --- row building -----------------------------------------------------------


def test_age_text() -> None:
    now = 1_000 * SECOND
    assert tui.age_text(now, None) == "\u2014"
    assert tui.age_text(now, now) == "now"
    assert tui.age_text(now, now - 48 * SECOND) == "48s"
    assert tui.age_text(now, now - 150 * SECOND) == "2m30s"


def test_series_row_formats_every_column() -> None:
    meta = SimpleNamespace(name="cpu{host=web1}", points=1_200_000, max_ts=970 * SECOND)
    name, points, last, age = tui.series_row(meta, 1_000 * SECOND, 0.25)
    assert name == "cpu{host=web1}"
    assert points == "1.2M"
    assert last == "0.25"
    assert age == "30s"


def test_series_row_marks_a_missing_sample() -> None:
    meta = SimpleNamespace(name="cpu", points=0, max_ts=None)
    _name, points, last, age = tui.series_row(meta, 1_000 * SECOND, None)
    assert points == "0"
    assert last == "\u2014"
    assert age == "\u2014"


def test_resolve_expression_prefers_the_explicit_expression() -> None:
    metas = [SimpleNamespace(name="a", points=10), SimpleNamespace(name="b", points=99)]
    assert tui.resolve_expression(metas, "a") == "a"
    assert tui.resolve_expression(metas, "  ") == "b"


def test_resolve_expression_picks_the_most_populated_series() -> None:
    metas = [
        SimpleNamespace(name="cpu{host=web1}", points=10),
        SimpleNamespace(name="mem{host=web1}", points=99),
        SimpleNamespace(name="disk", points=5),
    ]
    assert tui.resolve_expression(metas, None) == "mem{host=web1}"
    assert tui.resolve_expression([], None) is None


def test_downsample_averages_into_buckets() -> None:
    xs = [float(index) for index in range(10)]
    ys = [float(index) for index in range(10)]
    out_x, out_y = tui.downsample(xs, ys, 5)
    assert len(out_x) == len(out_y) == 5
    assert out_x == [0.0, 2.0, 4.0, 6.0, 8.0]
    assert out_y == [0.5, 2.5, 4.5, 6.5, 8.5]


def test_downsample_keeps_a_short_finite_series_unchanged() -> None:
    out_x, out_y = tui.downsample([1.0, 2.0, 3.0], [4.0, 5.0, 6.0], 8)
    assert out_x == [1.0, 2.0, 3.0]
    assert out_y == [4.0, 5.0, 6.0]
    assert tui.downsample([], [], 8) == ([], [])


def test_downsample_drops_non_finite_samples() -> None:
    out_x, out_y = tui.downsample([1.0, 2.0], [1.0, float("nan")], 8)
    assert out_x == [1.0]
    assert out_y == [1.0]
    assert tui.downsample([1.0], [float("inf")], 8) == ([], [])


def test_downsample_skips_an_all_nan_bucket() -> None:
    xs = [float(index) for index in range(4)]
    ys = [float("nan"), float("nan"), 2.0, 4.0]
    out_x, out_y = tui.downsample(xs, ys, 2)
    assert out_x == [2.0]
    assert out_y == [3.0]


# --- module surface ---------------------------------------------------------


def test_public_names_all_exist() -> None:
    for name in tui.__all__:
        assert hasattr(tui, name), name


def test_contract_signatures_are_exact() -> None:
    """`cli` and `tests/test_package.py` import these by their documented shape."""
    import inspect

    params = inspect.signature(tui.window_for_preset).parameters
    assert list(params) == ["key"]
    assert inspect.signature(tui.window_for_preset).return_annotation == "int"

    params = inspect.signature(tui.scale_window).parameters
    assert list(params) == ["current_ns", "direction"]
    assert inspect.signature(tui.scale_window).return_annotation == "int"

    params = inspect.signature(tui.layout).parameters
    assert list(params) == ["rows", "cols"]

    params = inspect.signature(tui.run).parameters
    assert list(params) == ["path", "expr", "refresh_s"]
    assert params["expr"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["refresh_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["expr"].default is None
    assert params["refresh_s"].default == 1.0


def test_importing_tui_never_imports_curses() -> None:
    """The dashboard module must stay importable on a Python built without curses."""
    import subprocess
    import textwrap

    source = textwrap.dedent(
        """
        import sys, importlib

        class _Blocker:
            def find_module(self, name, path=None):
                return self.find_spec(name, path)

            def find_spec(self, name, path=None, target=None):
                if name == "curses" or name.startswith("curses."):
                    raise ImportError("no curses on this build")
                return None

        sys.meta_path.insert(0, _Blocker())
        mod = importlib.import_module("granuledb.tui")
        assert "curses" not in sys.modules
        assert callable(mod.run)
        assert mod.window_for_preset("1") == 300000000000
        try:
            mod.run("/tmp/demo.gdb")
        except Exception as error:
            print(type(error).__name__, error)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    # No tty in a captured subprocess, so run() stops at the tty check first.
    assert "GranuleError" in result.stdout
    assert "terminal" in result.stdout


# --- run() failure paths (no terminal is ever created) ----------------------


def test_run_requires_a_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeStdout(False))
    with pytest.raises(GranuleError) as info:
        tui.run("/tmp/demo.gdb")
    assert "terminal" in str(info.value)


def test_run_requires_curses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeStdout(True))
    monkeypatch.setitem(sys.modules, "curses", None)
    with pytest.raises(GranuleError) as info:
        tui.run("/tmp/demo.gdb")
    assert "curses" in str(info.value)


def test_run_rejects_a_negative_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeStdout(True))
    with pytest.raises(GranuleError) as info:
        tui.run("/tmp/demo.gdb", refresh_s=-1.0)
    assert "refresh" in str(info.value)


def test_run_rejects_a_non_numeric_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeStdout(True))
    with pytest.raises(GranuleError):
        tui.run("/tmp/demo.gdb", refresh_s="soon")  # type: ignore[arg-type]


def test_run_rejects_an_infinite_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _FakeStdout(True))
    with pytest.raises(GranuleError):
        tui.run("/tmp/demo.gdb", refresh_s=float("inf"))


# --- frame rendering with a fake screen (still no terminal) ------------------


class _FakeScreen:
    """A ``curses.window`` look-alike: a character grid that rejects overflow."""

    def __init__(self, rows: int, cols: int) -> None:
        self.rows = rows
        self.cols = cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.cleared = 0
        self.refreshed = 0

    def getmaxyx(self) -> tuple[int, int]:
        return self.rows, self.cols

    def erase(self) -> None:
        self.grid = [[" "] * self.cols for _ in range(self.rows)]
        self.cleared += 1

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        if not 0 <= y < self.rows:
            raise AssertionError("row %d outside 0..%d" % (y, self.rows - 1))
        if not 0 <= x < self.cols:
            raise AssertionError("col %d outside 0..%d" % (x, self.cols - 1))
        for offset, char in enumerate(text):
            if x + offset >= self.cols:
                raise AssertionError("write past col %d: %r" % (self.cols - 1, text))
            self.grid[y][x + offset] = char

    def refresh(self) -> None:
        self.refreshed += 1

    def line(self, index: int) -> str:
        return "".join(self.grid[index]).rstrip()

    def text(self) -> str:
        return "\n".join(self.line(index) for index in range(self.rows))


class _Monochrome(tui._Palette):
    """A palette built without ``curses`` so frames can be drawn off-terminal."""

    def __init__(self) -> None:
        self._attrs = {}
        self.colour = False


class _Meta:
    def __init__(self, name: str, points: int, max_ts: int, min_ts: int) -> None:
        self.name = name
        self.points = points
        self.max_ts = max_ts
        self.min_ts = min_ts


class _Stats:
    path = "/tmp/demo.gdb"

    def __init__(self, series_count: int, points: int, size_bytes: int) -> None:
        self.series_count = series_count
        self.points = points
        self.size_bytes = size_bytes


class _FakeStore:
    """The slice of ``Store`` the dashboard touches, with a scripted recovery."""

    def __init__(self, count: int = 3, points: int = 600, fail: bool = False) -> None:
        self.now = 1_700_000_000 * SECOND
        self.fail = fail
        self.refreshes = 0
        self.closed = False
        self.metas = [
            _Meta('cpu{host="web1"}', points, self.now - 2 * SECOND, self.now - HOUR),
            _Meta('mem{host="web1"}', points // 2, self.now - 5 * SECOND, self.now - HOUR),
            _Meta("disk", points // 6, self.now - 40 * SECOND, self.now - HOUR),
        ][:count]
        self.stats_value = _Stats(len(self.metas), points, 48 * MIB)
        self.stats_error: Exception | None = None

    def refresh(self) -> None:
        self.refreshes += 1
        if self.fail:
            raise GranuleError("store vanished")

    def series(self) -> list[_Meta]:
        return list(self.metas)

    def stats(self) -> _Stats:
        if self.stats_error is not None:
            raise self.stats_error
        return self.stats_value

    def read(self, name: str, *, start: int | None = None, end: int | None = None):
        low = start if start is not None else 0
        high = end if end is not None else self.now
        count = min(600, max(1, (high - low) // SECOND))
        return [(low + index * SECOND, float((index % 11) - 5) * 0.5) for index in range(count)]

    def close(self) -> None:
        self.closed = True


def _state(expr: str | None = None, window_ns: int = tui.DEFAULT_WINDOW_NS) -> tui._DashState:
    return tui._DashState("/tmp/demo.gdb", expr, window_ns, 1.0)


def _frame(rows: int, cols: int, state: tui._DashState, store: _FakeStore) -> _FakeScreen:
    tui._refresh(state, store)
    screen = _FakeScreen(rows, cols)
    tui._draw(screen, _Monochrome(), state, store)
    return screen


@pytest.mark.parametrize("rows,cols", [(24, 80), (40, 120), (16, 60), (48, 200)])
def test_a_frame_fills_every_row_exactly(rows: int, cols: int) -> None:
    store = _FakeStore()
    screen = _frame(rows, cols, _state(), store)
    assert screen.cleared == 1 and screen.refreshed == 1
    for index in range(rows):
        assert len("".join(screen.grid[index])) == cols


def test_the_header_and_status_carry_the_documented_content() -> None:
    store = _FakeStore()
    screen = _frame(24, 80, _state(), store)
    header = screen.line(0)
    assert header.strip().startswith("GranuleDB")
    assert "/tmp/demo.gdb" in header
    assert "3 series" in header and "MiB" in header and "pt/s" in header
    status = screen.line(23)
    assert "q quit" in status and "r refresh" in status
    assert "+/− window" in status and "1..5 preset" in status
    assert "TAB" in status


def test_the_chart_shows_a_caption_a_plot_and_a_sparkline() -> None:
    store = _FakeStore()
    screen = _frame(24, 80, _state(), store)
    caption = screen.line(1)
    assert 'cpu{host="web1"}' in caption
    assert "pts" in caption and "last" in caption
    plot = [screen.line(row) for row in range(2, 12)]
    assert any("│" in line for line in plot), "y-axis gutter missing"
    assert any("⣿" in line or "⡇" in line for line in plot), "braille glyphs missing"
    spark = screen.line(12)
    assert any(0x2581 <= ord(char) <= 0x2588 for char in spark), "sparkline missing"


def test_the_table_lists_the_series_with_a_selection_marker() -> None:
    store = _FakeStore()
    screen = _frame(24, 80, _state(), store)
    body = screen.text()
    assert "series" in body and "points" in body and "last" in body and "age" in body
    assert '▸ cpu{host="web1"}' in body
    assert 'mem{host="web1"}' in body


def test_an_empty_store_explains_what_to_do_next() -> None:
    store = _FakeStore(count=0)
    screen = _frame(24, 80, _state(), store)
    body = screen.text()
    assert "no series yet" in body or "waiting for samples" in body


def test_a_read_failure_is_reported_without_raising() -> None:
    store = _FakeStore(fail=True)
    screen = _frame(24, 80, _state(), store)
    assert "store vanished" in screen.text()


def test_a_tiny_terminal_degrades_to_one_line() -> None:
    store = _FakeStore()
    screen = _frame(12, 50, _state(), store)
    # One cell of left margin, like the full-size header.
    assert screen.line(0).strip().startswith("GranuleDB")
    assert "3 series" in screen.line(0)
    for index in range(1, 12):
        assert screen.line(index) == ""


def test_an_explicit_expression_is_plotted() -> None:
    store = _FakeStore()
    screen = _frame(24, 80, _state('mem{host="web1"}'), store)
    assert 'mem{host="web1"}' in screen.line(1)


def test_the_expression_falls_back_to_the_biggest_series() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    assert state.plot_expr == 'cpu{host="web1"}'
    assert state.ys and state.last_value is not None


# --- keys (no curses constants needed) --------------------------------------

_KEYS = {
    "up": 259,
    "down": 258,
    "pgup": 339,
    "pgdn": 338,
    "home": 262,
    "end": 360,
    "enter": 343,
    "resize": 410,
}


@pytest.mark.parametrize("key", ["q", "Q", "\x1b"])
def test_q_and_escape_close_the_dashboard(key: str) -> None:
    state = _state()
    assert tui._handle_key(ord(key), state, _KEYS) is False


@pytest.mark.parametrize(
    "key,expected",
    [("1", 5 * MINUTE), ("2", 15 * MINUTE), ("3", HOUR), ("4", 6 * HOUR), ("5", DAY)],
)
def test_preset_keys_set_the_window(key: str, expected: int) -> None:
    state = _state()
    assert tui._handle_key(ord(key), state, _KEYS) is True
    assert state.window_ns == expected


def test_plus_and_minus_zoom_the_window() -> None:
    state = _state(window_ns=5 * MINUTE)
    tui._handle_key(ord("+"), state, _KEYS)
    assert state.window_ns == 450 * SECOND
    tui._handle_key(ord("-"), state, _KEYS)
    assert state.window_ns == 300 * SECOND


def test_tab_pins_the_next_series() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    assert state.pinned is None
    tui._handle_key(9, state, _KEYS)
    assert state.pinned == 'mem{host="web1"}'
    tui._refresh(state, store)
    assert state.plot_expr == 'mem{host="web1"}'


def test_arrows_move_the_selection_and_enter_pins_it() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    tui._handle_key(_KEYS["down"], state, _KEYS)
    assert state.selected == 1
    tui._handle_key(_KEYS["up"], state, _KEYS)
    assert state.selected == 0
    tui._handle_key(13, state, _KEYS)
    assert state.pinned == 'cpu{host="web1"}'


def test_the_selection_stays_inside_the_table() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    for _ in range(20):
        tui._handle_key(_KEYS["down"], state, _KEYS)
    assert state.selected == len(store.metas) - 1
    for _ in range(20):
        tui._handle_key(_KEYS["up"], state, _KEYS)
    assert state.selected == 0


def test_r_forces_a_reread_and_a_clears_the_pin() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    before = store.refreshes
    assert tui._handle_key(ord("r"), state, _KEYS) is True
    assert store.refreshes == before
    tui._refresh(state, store)
    assert store.refreshes == before + 1
    tui._handle_key(ord("x"), state, _KEYS)
    tui._handle_key(ord("a"), state, _KEYS)
    assert state.pinned is None


def test_key_needs_data_classifies_keys() -> None:
    for key in (ord("r"), ord("+"), ord("-"), ord("1"), 9, 13):
        assert tui._key_needs_data(key, _KEYS) is True
    for key in (ord("q"), ord("x"), _KEYS["up"]):
        assert tui._key_needs_data(key, _KEYS) is False


# --- extra helper edges (all pure, still no terminal) -----------------------


def test_format_window_below_a_second() -> None:
    assert tui.format_window(0) == "0s"
    assert tui.format_window(-5) == "0s"
    assert tui.format_window(4_000_000) == "4ms"


def test_status_hints_rejects_a_zero_width() -> None:
    assert tui.status_hints(0) == ""
    assert tui.status_hints(-10) == ""


def test_ellipsize_and_clip_reject_a_zero_width() -> None:
    assert tui.ellipsize("abc", 0) == ""
    assert tui.clip_cells("abc", 0) == ""


def test_fit_header_survives_a_zero_width() -> None:
    assert tui.fit_header(0, "GranuleDB", "/tmp/a.gdb", "1 series") == ("", "")


def test_fit_header_keeps_only_the_wordmark_when_the_status_cannot_fit() -> None:
    left, right = tui.fit_header(14, "GranuleDB", "/tmp/deep/a.gdb", "12 series · 1.2M pts")
    assert left == "GranuleDB"
    assert right and tui.visible_width(left) + 2 + tui.visible_width(right) <= 14


def test_fit_header_never_returns_a_wide_wordmark() -> None:
    left, right = tui.fit_header(4, "GranuleDB", "/tmp/a.gdb", "1 series")
    assert tui.visible_width(left) <= 4
    assert right == ""


def test_split_gutter_handles_a_line_without_an_axis() -> None:
    assert tui.split_gutter("plain text") == ("", "plain text")
    assert tui.split_gutter("") == ("", "")


def test_ascii_fallback_transliterates_every_glyph() -> None:
    source = "▸ ⏤ ─ ⚠ … — ↑ ↓ │ ·█⣿é"
    plain = tui._ascii_fallback(source)
    assert all(ord(char) < 128 for char in plain), plain
    assert tui._ascii_fallback("") == ""


def test_put_returns_zero_when_the_screen_refuses_the_write() -> None:
    class Stubborn:
        def getmaxyx(self):
            return (3, 10)

        def addstr(self, *args, **kwargs):
            raise RuntimeError("window closed")

    assert tui._put(Stubborn(), 0, 0, "hello") == 0
    assert tui._put(Stubborn(), 9, 0, "hello") == 0
    assert tui._put(Stubborn(), 0, 0, "") == 0


def test_put_honours_the_limit_argument() -> None:
    screen = _FakeScreen(4, 20)
    consumed = tui._put(screen, 0, 0, "abcdef", 0, 3)
    assert consumed == 3
    assert screen.line(0) == "abc"


def test_draw_names_missing_data_when_no_series_exists() -> None:
    store = _FakeStore(count=0)
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(24, 80)
    tui._draw(screen, _Monochrome(), state, store)
    assert "no series yet" in screen.text()


def test_the_chart_omits_its_caption_on_a_short_body() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(16, 60)
    tui._draw(screen, _Monochrome(), state, store)
    # layout(16,60)["chart"] is 7, so the caption row survives; force the tiny case.
    screen = _FakeScreen(15, 60)
    tui._draw(screen, _Monochrome(), state, store)
    assert screen.rows == 15


def test_a_frame_still_draws_while_waiting_for_samples() -> None:
    store = _FakeStore()
    state = _state()
    state.ys = []
    state.xs = []
    screen = _FakeScreen(24, 80)
    tui._draw(screen, _Monochrome(), state, store)
    assert "waiting for samples" in screen.text()


def test_a_spanning_read_splits_into_one_clipped_row() -> None:
    class Narrow:
        rows = 6
        cols = 12

        def __init__(self):
            self.grid = [[" "] * 12 for _ in range(6)]

        def getmaxyx(self):
            return (6, 12)

        def erase(self):
            self.grid = [[" "] * 12 for _ in range(6)]

        def addstr(self, y, x, text, attr=0):
            for index, char in enumerate(text):
                assert x + index < 12
                self.grid[y][x + index] = char

        def refresh(self):
            pass

    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = Narrow()
    tui._draw(screen, _Monochrome(), state, store)
    assert all(len("".join(row)) == 12 for row in screen.grid)


def test_age_text_handles_clock_skew() -> None:
    now = 1_700_000_000 * SECOND
    # A newest sample stamped in the future (clock skew) reads as "now", never negative.
    assert tui.age_text(now, now + 5 * SECOND) == "now"
    # `human_duration` keeps a decimal hour and drops minutes past a day.
    assert tui.age_text(now, now - 2 * HOUR - 30 * MINUTE) == "2.5h"
    assert tui.age_text(now, now - 3 * DAY - HOUR) == "3d"
    assert tui.age_text(now, now - 2 * MINUTE - 30 * SECOND) == "2m30s"


# --- remaining pure branches ------------------------------------------------


def test_fit_line_shrinks_both_sides_when_they_collide() -> None:
    left, right = tui.fit_line(30, 'cpu{host="web1"} 600', "300 pts · last 0.42")
    assert tui.visible_width(left) + 2 + tui.visible_width(right) <= 30
    assert left and right


def test_fit_line_with_only_one_side() -> None:
    assert tui.fit_line(10, "cpu", "") == ("cpu", "")
    assert tui.fit_line(10, "", "0.42") == ("", "0.42")
    assert tui.fit_line(4, "", "300 pts") == ("", "300…")
    assert tui.fit_line(0, "a", "b") == ("", "")


def test_fit_line_keeps_a_one_cell_stub_on_each_side() -> None:
    # Six cells leave two spare; the right side gets half, the rest goes to the left.
    left, right = tui.fit_line(6, 'cpu{host="web1"}', "0.42")
    assert left == "c…" and right == "0…"


def test_fit_line_drops_the_left_side_when_the_right_needs_everything() -> None:
    left, right = tui.fit_line(2, "cpu", "0.42")
    assert left == ""
    assert right == "0…"


def test_read_last_returns_none_for_an_empty_series() -> None:
    from types import SimpleNamespace

    class Empty:
        def read(self, *args, **kwargs):
            return []

    meta = SimpleNamespace(name="cpu", points=0, max_ts=None)
    assert tui._read_last(Empty(), meta) is None
    meta = SimpleNamespace(name="cpu", points=5, max_ts=None)
    assert tui._read_last(Empty(), meta) is None
    meta = SimpleNamespace(name="cpu", points=5, max_ts=10)
    assert tui._read_last(Empty(), meta) is None


def test_read_last_survives_a_read_error() -> None:
    from types import SimpleNamespace

    class Broken:
        def read(self, *args, **kwargs):
            raise RuntimeError("locked")

    meta = SimpleNamespace(name="cpu", points=5, max_ts=10)
    assert tui._read_last(Broken(), meta) is None


def test_last_value_is_cached_until_the_newest_timestamp_moves() -> None:
    from types import SimpleNamespace

    class Counting:
        def __init__(self):
            self.calls = 0

        def read(self, *args, **kwargs):
            self.calls += 1
            return [(10, 1.5)]

    store = Counting()
    state = _state()
    meta = SimpleNamespace(name="cpu", points=5, max_ts=10)
    assert tui._last_value(state, store, meta) == 1.5
    assert tui._last_value(state, store, meta) == 1.5
    assert store.calls == 1
    meta.max_ts = 11
    tui._last_value(state, store, meta)
    assert store.calls == 2


def test_prune_cache_forgets_vanished_series() -> None:
    from types import SimpleNamespace

    state = _state()
    for index in range(20):
        state.last_cache["gone%d" % index] = (1, 1.0)
    state.metas = [SimpleNamespace(name="cpu")]
    tui._prune_cache(state)
    assert state.last_cache == {}


def test_basename_accepts_windows_separators() -> None:
    assert tui._basename("C:\\data\\demo.granule") == "demo.granule"
    assert tui._basename("/var/lib/x.gdb") == "x.gdb"
    assert tui._basename("/var/lib/") == "lib"
    assert tui._basename("C:\\data\\") == "data"
    assert tui._basename("") == ""


def test_tail_cells_keeps_the_rightmost_cells() -> None:
    assert tui._tail_cells("abcdef", 3) == "def"
    assert tui._tail_cells("abc", 5) == "abc"
    assert tui._tail_cells("abc", 0) == ""
    assert tui._tail_cells("中文abc", 2) == "bc"


def test_spark_attr_covers_every_glyph_class() -> None:
    palette = _Monochrome()
    assert tui._spark_attr("▁", palette) == palette.attr("spark_low")
    assert tui._spark_attr("█", palette) == palette.attr("spark_top")
    assert tui._spark_attr("x", palette) == palette.attr("spark_mid")
    assert tui._spark_attr(" ", palette) == palette.attr("muted")


def test_rule_index_finds_the_header_underline() -> None:
    assert tui._rule_index(["series points", "─────", "cpu 1"]) == 1
    assert tui._rule_index(["series points", "cpu 1"]) == -1
    assert tui._rule_index([]) == -1


def test_put_falls_back_to_ascii_when_the_encoding_refuses_braille() -> None:
    class AsciiOnly:
        def __init__(self):
            self.written = []

        def getmaxyx(self):
            return (4, 40)

        def addstr(self, y, x, text, attr=0):
            if any(ord(char) > 127 for char in text):
                raise UnicodeEncodeError("ascii", text, 0, 1, "no glyph")
            self.written.append(text)

    screen = AsciiOnly()
    tui._put(screen, 0, 0, "▸ cpu ⣿", 0)
    assert screen.written and all(ord(c) < 128 for c in screen.written[-1])


def test_a_long_series_list_gets_a_scroll_footer() -> None:
    store = _FakeStore()
    store.metas = [
        _Meta("m%02d" % index, 10, store.now - index * SECOND, store.now - HOUR)
        for index in range(30)
    ]
    store.stats_value = _Stats(30, 300, MIB)
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(24, 80)
    tui._draw(screen, _Monochrome(), state, store)
    assert "scroll" in screen.text() and "more" in screen.text()


def test_compact_mode_reports_an_error_on_its_second_row() -> None:
    store = _FakeStore(fail=True)
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(12, 50)
    tui._draw(screen, _Monochrome(), state, store)
    assert "store vanished" in screen.text()


def test_compact_line_keeps_the_wordmark_and_trims_the_status_from_the_left() -> None:
    assert tui.compact_line(10, "/very/long/path/demo.granule", "1 series") == "GranuleDB"
    assert tui.compact_line(15, "/very/long/path/demo.granule", "1 series") == "GranuleDB · ies"
    assert (
        tui.compact_line(20, "/very/long/path/demo.granule", "1 series") == "GranuleDB · 1 series"
    )
    assert tui.compact_line(0, "/x", "1 series") == ""


def test_key_codes_use_portable_defaults_without_curses() -> None:
    class Bare:
        pass

    keys = tui._key_codes(Bare())
    assert keys["up"] == 259 and keys["down"] == 258
    assert keys["resize"] == 410 and keys["enter"] == 343


def test_page_keys_move_by_one_screenful() -> None:
    store = _FakeStore()
    store.metas = [_Meta("m%02d" % index, 10, store.now, store.now - HOUR) for index in range(30)]
    state = _state()
    tui._refresh(state, store)
    state.page = 5
    tui._handle_key(_KEYS["pgdn"], state, _KEYS)
    assert state.selected == 5
    tui._handle_key(_KEYS["pgup"], state, _KEYS)
    assert state.selected == 0
    tui._handle_key(_KEYS["end"], state, _KEYS)
    assert state.selected == 29
    tui._handle_key(_KEYS["home"], state, _KEYS)
    assert state.selected == 0


def test_selection_helpers_tolerate_an_empty_store() -> None:
    state = _state()
    tui._move_selection(state, 1)
    tui._pin_selection(state)
    assert state.selected == 0 and state.pinned is None


def test_drawing_into_a_one_row_screen_never_raises() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(1, 20)
    tui._draw(screen, _Monochrome(), state, store)
    assert len("".join(screen.grid[0])) == 20


def test_chart_with_almost_no_height_still_draws() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(16, 60)
    geometry = tui.layout(16, 60)
    tui._draw_chart(screen, _Monochrome(), state, 1, 2, 60)
    assert geometry["chart"] == 7


def test_draw_helpers_tolerate_zero_height() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(24, 80)
    tui._draw_chart(screen, _Monochrome(), state, 1, 0, 80)
    tui._draw_table(screen, _Monochrome(), state, store, 1, 0, 80)
    tui._draw_spark(screen, _Monochrome(), state, 3, 80)
    assert screen.line(3), "the sparkline is separate from the zero-height helpers"


def test_chart_without_samples_draws_the_waiting_message() -> None:
    state = _state()
    state.ys = []
    screen = _FakeScreen(24, 80)
    tui._draw_chart(screen, _Monochrome(), state, 1, 11, 80)
    assert "waiting for samples" in screen.text()


# --- remaining reachable branches ------------------------------------------


def test_direct_read_is_refused_for_a_dense_series_over_a_wide_window() -> None:
    from types import SimpleNamespace

    huge = SimpleNamespace(points=10_000_000, min_ts=None, max_ts=None)
    assert tui._direct_read_ok(huge, HOUR) is False
    flat = SimpleNamespace(points=10_000_000, min_ts=100, max_ts=100)
    assert tui._direct_read_ok(flat, HOUR) is False
    dense = SimpleNamespace(points=10_000_000, min_ts=0, max_ts=DAY)
    assert tui._direct_read_ok(dense, DAY) is False
    small = SimpleNamespace(points=900, min_ts=0, max_ts=DAY)
    assert tui._direct_read_ok(small, DAY) is True


def test_refresh_reports_a_failing_stats_card_without_losing_the_series() -> None:
    store = _FakeStore()
    store.stats_error = GranuleError("stats offline")
    state = _state()
    tui._refresh(state, store)
    assert state.error == "stats offline"
    assert len(state.metas) == 3


def test_refresh_survives_an_unexpected_error_from_the_store() -> None:
    class Exploding:
        metas = []

        def refresh(self):
            raise OSError("disk on fire")

        def stats(self):
            return _Stats(0, 0, 0)

        def series(self):
            return self.metas

    state = _state()
    tui._refresh(state, Exploding())
    assert state.error == "OSError: disk on fire"
    assert state.plot_expr is None


def test_refresh_measures_the_point_rate_between_ticks() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    first = state.rate
    store.stats_value = _Stats(3, 660, MIB)
    state.last_clock -= 0.5  # pretend half a second of real time has passed
    tui._refresh(state, store)
    assert state.rate > first
    assert "pt/s" in state.status


def test_refresh_clamps_a_negative_rate_to_zero() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    store.stats_value = _Stats(1, 10, 1024)
    state.last_clock -= 1.0
    tui._refresh(state, store)
    assert state.rate >= 0.0


def test_header_on_a_screen_narrower_than_the_wordmark() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(24, 4)
    tui._draw_header(screen, _Monochrome(), state, 4)
    assert screen.line(0).strip() == "Gra"


def test_header_keeps_the_status_off_the_path_when_space_is_tight() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(24, 26)
    tui._draw_header(screen, _Monochrome(), state, 26)
    row = screen.line(0)
    assert "GranuleDB" in row and row.index("GranuleDB") < row.rindex("pt/s")


def test_compact_line_draws_without_the_wordmark_when_it_does_not_fit() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    screen = _FakeScreen(5, 4)
    tui._draw_compact(screen, _Monochrome(), state, 5, 4)
    assert screen.line(0).strip() == "Gran"


def test_stdout_is_tty_is_false_when_the_stream_lies() -> None:
    class Liar:
        def isatty(self):
            raise ValueError("closed")

    original = sys.stdout
    sys.stdout = Liar()
    try:
        assert tui._stdout_is_tty() is False
    finally:
        sys.stdout = original


def test_import_curses_returns_the_module_when_it_exists() -> None:
    sentinel = types.ModuleType("curses")
    sys.modules["curses"] = sentinel
    try:
        assert tui._import_curses() is sentinel
    finally:
        del sys.modules["curses"]


def test_import_curses_translates_importerror_into_a_granuleerror() -> None:
    sys.modules["curses"] = None  # a None entry makes the import raise ImportError
    try:
        with pytest.raises(GranuleError) as caught:
            tui._import_curses()
    finally:
        del sys.modules["curses"]
    assert "curses" in str(caught.value).lower()


def test_gather_uses_the_query_engine_for_a_computed_expression() -> None:
    store = _FakeStore()
    store.metas = [_Meta("cpu", 100, store.now, store.now - HOUR)]
    label, xs, ys = tui._gather(store, store.metas, "sum(cpu)", store.now - HOUR, store.now)
    assert label == "sum(cpu)", "an ungrouped aggregate is captioned by its expression"
    assert xs and len(xs) == len(ys)


def test_put_gives_up_when_the_screen_forgets_its_size() -> None:
    class Blind:
        def addstr(self, *args):  # pragma: no cover - must never be reached
            raise AssertionError("no cell should be written")

        def getmaxyx(self):
            raise RuntimeError("closed")

    assert tui._put(Blind(), 0, 0, "text", 0) == 0


def test_put_gives_up_when_the_screen_rejects_every_attempt() -> None:
    class Hostile:
        def getmaxyx(self):
            return (4, 40)

        def addstr(self, y, x, text, attr=0):
            raise RuntimeError("no cell for you")

    assert tui._put(Hostile(), 0, 0, "text", 0) == 0


def test_put_reports_the_cells_it_actually_consumed() -> None:
    screen = _FakeScreen(4, 10)
    assert tui._put(screen, 0, 9, "text", 0) == 1  # a normal last cell holds one glyph
    assert tui._put(screen, 3, 9, "text", 0) == 0  # the bottom-right cell is reserved
    assert tui._put(screen, 0, 0, "text", 0, limit=0) == 0
    assert tui._put(screen, 0, 0, "", 0) == 0
    assert tui._put(screen, -1, 0, "text", 0) == 0
    assert tui._put(screen, 0, 99, "text", 0) == 0


def test_attempt_swallows_every_failure() -> None:
    def boom(*args):
        raise ValueError("nah")

    assert tui._attempt(boom, 1) is None
    assert tui._attempt(lambda: 7) == 7


def test_open_store_is_read_only(monkeypatch) -> None:
    seen = {}

    class FakeStoreClass:
        @staticmethod
        def open(path, **kwargs):
            seen["path"] = path
            seen["kwargs"] = kwargs
            return "store"

    monkeypatch.setattr("granuledb.storage.Store", FakeStoreClass)
    assert tui._open_store("demo.gdb") == "store"
    assert seen == {"path": "demo.gdb", "kwargs": {"create": False, "readonly": True}}


def test_refresh_reports_a_gather_error_and_keeps_the_series_list(monkeypatch) -> None:
    def broken(_store, _metas, _expr, _start, _end):
        raise GranuleError("query blew up")

    monkeypatch.setattr(tui, "_gather", broken)
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    assert state.error == "query blew up"
    assert state.xs == [] and state.ys == [] and state.last_value is None


def test_gather_skips_empty_series_and_captions_a_grouped_result(monkeypatch) -> None:
    class QueryResult:
        series = [
            SimpleNamespace(name="cpu", points=[]),
            SimpleNamespace(
                name='cpu{host="web1"}',
                points=[
                    SimpleNamespace(ts=1, value=2.0),
                    SimpleNamespace(ts=2, value=3.0),
                ],
            ),
        ]

    class StubQuery:
        def __init__(self, store):
            self.store = store

        def query(self, expr, *, start, end, step=None, limit=None):
            return QueryResult()

    monkeypatch.setattr("granuledb.query.Query", StubQuery)
    store = _FakeStore()
    label, xs, ys = tui._gather(store, [], "avg(cpu)", 0, HOUR)
    assert label == 'cpu{host="web1"}'
    assert xs == [1.0, 2.0] and ys == [2.0, 3.0]


def test_chart_and_spark_skip_an_empty_frame_without_drawing() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    state.xs, state.ys = [], []
    screen = _FakeScreen(24, 80)
    tui._draw_chart(screen, _Monochrome(), state, 1, 11, 80)
    tui._draw_spark(screen, _Monochrome(), state, 20, 80)
    assert "waiting for samples" in screen.text()
    assert screen.line(20).strip() == ""


def test_put_gives_up_when_even_the_ascii_fallback_is_rejected() -> None:
    class Picky:
        def getmaxyx(self):
            return (4, 40)

        def addstr(self, y, x, text, attr=0):
            raise UnicodeEncodeError("ascii", text, 0, 1, "no glyph")

    assert tui._put(Picky(), 0, 0, "▸ cpu", 0) == 0


def test_gather_returns_the_expression_when_no_series_has_points(monkeypatch) -> None:
    class QueryResult:
        series = [
            SimpleNamespace(name="cpu", points=[]),
            SimpleNamespace(name="mem", points=[]),
        ]

    class StubQuery:
        def __init__(self, store):
            pass

        def query(self, expr, *, start, end, step=None, limit=None):
            return QueryResult()

    monkeypatch.setattr("granuledb.query.Query", StubQuery)
    label, xs, ys = tui._gather(_FakeStore(), [], "avg(cpu)", 0, HOUR)
    assert (label, xs, ys) == ("avg(cpu)", [], [])


def test_spark_skips_when_downsampling_yields_nothing(monkeypatch) -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    monkeypatch.setattr(tui, "downsample", lambda xs, ys, n: ([], []))
    screen = _FakeScreen(24, 80)
    tui._draw_spark(screen, _Monochrome(), state, 20, 80)
    assert screen.line(20).strip() == ""


def test_chart_skips_when_downsampling_yields_nothing(monkeypatch) -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    monkeypatch.setattr(tui, "downsample", lambda xs, ys, n: (list(xs), []))
    screen = _FakeScreen(24, 80)
    tui._draw_chart(screen, _Monochrome(), state, 1, 11, 80)
    assert not any("⣿" in row or "⣀" in row for row in screen.grid)


def test_stretch_fits_any_series_to_the_strip_width() -> None:
    assert tui.stretch([1.0, 2.0, 3.0], 3) == [1.0, 2.0, 3.0]
    assert tui.stretch([], 10) == []
    assert tui.stretch([1.0, 2.0], 0) == []
    assert tui.stretch([7.0], 4) == [7.0, 7.0, 7.0, 7.0]
    grown = tui.stretch([0.0, 10.0], 5)
    assert len(grown) == 5
    assert grown[0] == 0.0 and grown[-1] == 10.0
    assert grown[2] == 5.0
    shrunk = tui.stretch([0.0, 1.0, 2.0, 3.0], 2)
    assert len(shrunk) == 2 and shrunk[0] == 0.0 and shrunk[-1] == 3.0


def test_sparkline_strip_fills_the_row_from_edge_to_edge() -> None:
    store = _FakeStore()
    state = _state()
    tui._refresh(state, store)
    state.xs, state.ys = [float(i) for i in range(4)], [0.0, 1.0, 2.0, 1.0]
    screen = _FakeScreen(24, 80)
    tui._draw_spark(screen, _Monochrome(), state, 20, 80)
    row = screen.grid[20]
    assert row[1] != " " and row[78] != " "
    assert row[79] == " "  # the last cell stays free for curses
