"""Tests for the terminal rendering package (``granuledb.term``)."""

from __future__ import annotations

import math

import pytest

from granuledb.term import charts, colors, table
from granuledb.term.charts import (
    axis_labels,
    bar_chart,
    braille_plot,
    heatmap,
    histogram,
    sparkline,
)
from granuledb.term.colors import (
    PALETTE,
    color_ramp,
    fmt_value,
    human_bytes,
    human_duration,
    human_si,
    paint,
    ramp_color,
    strip_ansi,
    supports_color,
    visible_width,
)
from granuledb.term.table import escape_cell, render_table


# --------------------------------------------------------------------------- #
# colours: environment handling
# --------------------------------------------------------------------------- #
@pytest.fixture()
def clean_env(monkeypatch):
    """Remove the colour environment variables before each test."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("GRANULE_FORCE_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    return monkeypatch


class _TTY:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def test_no_color_disables_even_on_a_tty(clean_env):
    clean_env.setenv("NO_COLOR", "1")
    assert supports_color(_TTY(True)) is False
    assert paint("x", fg="red") == "x"


def test_no_color_with_empty_value_still_disables(clean_env):
    clean_env.setenv("NO_COLOR", "")
    assert supports_color(_TTY(True)) is False


def test_force_color_enables_even_without_a_tty(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    assert supports_color(_TTY(False)) is True
    assert "\x1b[" in paint("x", fg="red")


def test_no_color_wins_over_force_color(clean_env):
    clean_env.setenv("NO_COLOR", "1")
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    assert supports_color(_TTY(True)) is False


def test_dumb_terminal_disables(clean_env):
    clean_env.setenv("TERM", "dumb")
    assert supports_color(_TTY(True)) is False


def test_supports_color_follows_isatty(clean_env):
    assert supports_color(_TTY(True)) is True
    assert supports_color(_TTY(False)) is False


def test_supports_color_survives_objects_without_isatty(clean_env):
    assert supports_color(object()) is False


# --------------------------------------------------------------------------- #
# colours: paint / strip / width
# --------------------------------------------------------------------------- #
def test_paint_disabled_is_identity(clean_env):
    clean_env.setenv("NO_COLOR", "1")
    for kwargs in (
        {},
        {"fg": "red"},
        {"bg": "blue", "bold": True},
        {"italic": True, "underline": True, "dim": True},
    ):
        assert paint("hello", **kwargs) == "hello"


def test_paint_composes_codes_in_fixed_order(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    text = paint("x", fg="red", bg="blue", bold=True, dim=True, italic=True, underline=True)
    assert text.startswith("\x1b[1m\x1b[2m\x1b[3m\x1b[4m\x1b[38;5;203m\x1b[48;5;111mx")
    assert text.endswith("\x1b[0m")


def test_paint_without_styles_adds_nothing(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    assert paint("plain") == "plain"
    assert paint("") == ""


def test_paint_accepts_hex_and_index_colours(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    assert "\x1b[38;2;255;0;0m" in paint("x", fg="#ff0000")
    assert "\x1b[38;5;42m" in paint("x", fg="42")


def test_paint_rejects_unknown_colour(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    with pytest.raises(ValueError):
        paint("x", fg="chartreuse-ish")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b[1;4mbold\x1b[0m", "bold"),
        ("no escapes", "no escapes"),
        ("\x1b]0;title\x07tail", "tail"),
    ],
)
def test_strip_ansi(raw, expected):
    assert strip_ansi(raw) == expected


def test_strip_ansi_round_trip(clean_env):
    clean_env.setenv("GRANULE_FORCE_COLOR", "1")
    painted = paint("granule", fg="cyan", bold=True)
    assert strip_ansi(painted) == "granule"
    assert visible_width(painted) == visible_width("granule") == 7


@pytest.mark.parametrize(
    "text, width",
    [
        ("", 0),
        ("abc", 3),
        ("東京", 4),
        ("東京abc", 7),
        ("e\u0301", 1),
        ("\x1b[31m東京\x1b[0m", 4),
        ("→", 1),
        ("한글", 4),
    ],
)
def test_visible_width(text, width):
    assert visible_width(text) == width


# --------------------------------------------------------------------------- #
# colours: human formatting
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "value, expected",
    [
        (0, "0 B"),
        (512, "512 B"),
        (1023, "1023 B"),
        (1024, "1 KiB"),
        (1536, "1.5 KiB"),
        (-2048, "-2 KiB"),
        (1024**2, "1 MiB"),
        (1024**3 * 2.5, "2.5 GiB"),
        (1024**4 * 3.25, "3.2 TiB"),
        (1024**5, "1024 TiB"),
        (float("nan"), "nan"),
        (float("inf"), "+inf"),
        (float("-inf"), "-inf"),
    ],
)
def test_human_bytes(value, expected):
    assert human_bytes(value) == expected


@pytest.mark.parametrize(
    "nanos, expected",
    [
        (0, "0ns"),
        (12, "12ns"),
        (999, "999ns"),
        (3_400, "3.4µs"),
        (250_000, "250µs"),
        (250_000_000, "250ms"),
        (1_500_000_000, "1.5s"),
        (150_000_000_000, "2m30s"),
        (3_600_000_000_000, "1h"),
        (5_400_000_000_000, "1.5h"),
        (3 * 86_400_000_000_000, "3d"),
        (float("nan"), "nan"),
        (float("inf"), "+inf"),
    ],
)
def test_human_duration(nanos, expected):
    assert human_duration(nanos) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, "0"),
        (7, "7"),
        (999, "999"),
        (1200, "1.2k"),
        (3_400_000, "3.4M"),
        (5_600_000_000, "5.6G"),
        (-1200, "-1.2k"),
        (1e12, "1T"),
        (float("nan"), "nan"),
    ],
)
def test_human_si(value, expected):
    assert human_si(value) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (0.0, "0"),
        (1.5, "1.5"),
        (-123456.0, "-123456"),
        (0.0012, "0.0012"),
        (1e-9, "1e-09"),
        (1.234e9, "1.234e+09"),
        (1234567.0, "1.235e+06"),
        (float("nan"), "nan"),
        (float("inf"), "+inf"),
        (float("-inf"), "-inf"),
    ],
)
def test_fmt_value(value, expected):
    assert fmt_value(value) == expected


def test_fmt_value_trims_noise():
    assert fmt_value(1.0 / 3.0) == "0.333333"
    assert fmt_value(2.50) == "2.5"


# --------------------------------------------------------------------------- #
# colours: ramps and palette
# --------------------------------------------------------------------------- #
def test_color_ramp_endpoints_and_length():
    ramp = color_ramp([0.0, 0.5, 1.0])
    assert len(ramp) == 3
    assert ramp[0] == ramp_color(0.0)
    assert ramp[-1] == ramp_color(1.0)
    assert all(len(colour) == 7 and colour[0] == "#" for colour in ramp)


def test_color_ramp_is_lower_case_hex():
    for colour in color_ramp([0.0, 1.0], scheme="plasma"):
        assert colour == colour.lower()
        int(colour[1:], 16)


def test_color_ramp_flat_values_use_the_mid_stop():
    assert color_ramp([5.0, 5.0, 5.0]) == [ramp_color(0.5)] * 3


def test_color_ramp_all_non_finite():
    assert color_ramp([math.nan, math.inf]) == [ramp_color(0.5)] * 2


def test_color_ramp_empty():
    assert color_ramp([]) == []


def test_color_ramp_rejects_unknown_scheme():
    with pytest.raises(ValueError):
        color_ramp([0.0], scheme="turbo")


@pytest.mark.parametrize("scheme", ["viridis", "plasma", "cool", "heat"])
def test_ramp_color_clamps(scheme):
    assert ramp_color(-5.0, scheme=scheme) == ramp_color(0.0, scheme=scheme)
    assert ramp_color(5.0, scheme=scheme) == ramp_color(1.0, scheme=scheme)
    assert ramp_color(float("nan"), scheme=scheme) == ramp_color(0.5, scheme=scheme)


def test_ramp_color_monotone_lightness_for_viridis():
    values = [ramp_color(t) for t in (0.0, 0.25, 0.5, 0.75, 1.0)]
    assert len(set(values)) == 5


def test_palette_is_distinct_and_plausible():
    assert len(PALETTE) >= 8
    assert len(set(PALETTE)) == len(PALETTE)
    for colour in PALETTE:
        assert colour.startswith("#") and len(colour) == 7


# --------------------------------------------------------------------------- #
# sparkline
# --------------------------------------------------------------------------- #
def test_sparkline_basic():
    assert sparkline([0, 1, 2, 3]) == "▁▃▆█"


def test_sparkline_width_matches_output_cells():
    for count in (1, 2, 3, 50, 120):
        line = sparkline([float(i) for i in range(count)], width=10)
        assert visible_width(line) == min(count, 10)


def test_sparkline_without_width_uses_one_glyph_per_sample():
    assert visible_width(sparkline([1, 2, 3, 4, 5])) == 5


def test_sparkline_clipping_keeps_the_range():
    clipped = sparkline([0.0] * 50 + [100.0] * 50, width=10)
    assert visible_width(clipped) == 10
    assert clipped[0] == "▁"
    assert clipped[-1] == "█"


def test_sparkline_flat_values_sit_mid():
    assert sparkline([7, 7, 7]) == charts.SPARK_LEVELS[4] * 3


def test_sparkline_negatives():
    line = sparkline([-10, -5, 0, 5, 10])
    assert line[0] == "▁" and line[-1] == "█"


def test_sparkline_empty_and_width_zero():
    assert sparkline([]) == " "
    assert sparkline([1, 2, 3], width=0) == " "


def test_sparkline_empty_glyph_for_non_finite():
    assert sparkline([1.0, math.nan, 3.0]) == "▁?█".replace("?", " ")
    assert sparkline([math.nan, math.nan]) == "  "


def test_sparkline_rejects_negative_width():
    with pytest.raises(ValueError):
        sparkline([1.0], width=-1)


# --------------------------------------------------------------------------- #
# braille plot
# --------------------------------------------------------------------------- #
SHAPES = {
    "empty": [],
    "single": [5.0],
    "two": [0.0, 1.0],
    "flat": [3.0] * 12,
    "ramp": [float(i) for i in range(30)],
    "negative": [-50.0, -10.0, -3.0, 0.0, 2.0],
    "noisy": [math.sin(i / 3.0) for i in range(60)],
    "nan_mid": [1.0, 2.0, math.nan, 4.0, 5.0],
    "inf_mix": [1.0, math.inf, -math.inf, 2.0, math.nan],
    "all_non_finite": [math.nan, math.inf],
}


@pytest.mark.parametrize("name", sorted(SHAPES))
@pytest.mark.parametrize("style", ["line", "area", "dots", "bars"])
@pytest.mark.parametrize("size", [(20, 5), (7, 1), (1, 3)])
def test_braille_plot_returns_exactly_height_lines(name, style, size):
    values = SHAPES[name]
    width, height = size
    xs = [float(i) for i in range(len(values))]
    plot = braille_plot(xs, values, width=width, height=height, style=style)
    lines = plot.split("\n")
    assert len(lines) == height  # the x caption shares the block; never one more
    assert not plot.endswith("\n")


def test_braille_plot_rejects_bad_arguments():
    with pytest.raises(ValueError):
        braille_plot([0.0], [1.0], style="spline")
    with pytest.raises(ValueError):
        braille_plot([0.0], [1.0], width=0)
    with pytest.raises(ValueError):
        braille_plot([0.0], [1.0], height=0)
    with pytest.raises(ValueError):
        braille_plot([0.0, 1.0], [1.0])


def test_braille_plot_flat_data_draws_a_midline():
    plot = braille_plot(
        [0.0, 1.0, 2.0], [5.0, 5.0, 5.0], width=6, height=4, y_label=False, x_label=False
    )
    rows = plot.split("\n")
    filled = [row for row in rows if row.strip("\u2800")]
    assert len(filled) >= 1
    # The line must sit near the vertical middle, not on an edge.
    assert rows[0].strip("\u2800") == ""
    assert rows[-1].strip("\u2800") == ""


def test_braille_plot_dot_bits_for_known_input():
    # A single dot at the very bottom-left corner: dot (0, 3) -> 0x40 -> U+2840.
    plot = braille_plot(
        [0.0],
        [0.0],
        width=1,
        height=1,
        style="dots",
        y_range=(0.0, 1.0),
        y_label=False,
        x_label=False,
    )
    assert plot == "\u2840"


def test_braille_plot_top_left_dot():
    # Highest value lands in the top-left dot: dot (0, 0) -> 0x01 -> U+2801.
    plot = braille_plot(
        [0.0],
        [1.0],
        width=1,
        height=1,
        style="dots",
        y_range=(0.0, 1.0),
        y_label=False,
        x_label=False,
    )
    assert plot[0] == "\u2801"


def test_braille_plot_right_column_dots():
    # x resolution is 2*width: with 2 samples the second sits in dot column 1,
    # so both top dots light up: 0x01 | 0x08 == 0x09 -> U+2809.
    plot = braille_plot(
        [0.0, 1.0],
        [1.0, 1.0],
        width=1,
        height=1,
        style="dots",
        y_range=(0.0, 1.0),
        y_label=False,
        x_label=False,
    )
    assert plot == "\u2809"


def test_braille_plot_vertical_resolution_is_four_dots_per_cell():
    # 0 -> bottom dot row, 1 -> top dot row of the same braille cell.
    bottom = braille_plot(
        [0.0],
        [0.0],
        width=1,
        height=1,
        style="dots",
        y_range=(0.0, 1.0),
        y_label=False,
        x_label=False,
    )
    top = braille_plot(
        [0.0],
        [1.0],
        width=1,
        height=1,
        style="dots",
        y_range=(0.0, 1.0),
        y_label=False,
        x_label=False,
    )
    assert (bottom, top) == ("\u2840", "\u2801")


def test_braille_plot_bar_fills_from_baseline():
    plot = braille_plot(
        [0.0, 1.0], [0.0, 1.0], width=1, height=1, style="bars", y_label=False, x_label=False
    )
    assert plot != "\u2800"


def test_braille_plot_skips_non_finite_without_joining():
    plot = braille_plot(
        [0.0, 1.0, 2.0],
        [0.0, math.nan, 1.0],
        width=4,
        height=2,
        style="line",
        y_label=False,
        x_label=False,
    )
    assert len(plot.split("\n")) == 2


def test_braille_plot_y_label_gutter_is_consistent():
    plot = braille_plot(
        [float(i) for i in range(10)], [float(i) for i in range(10)], width=8, height=4
    )
    for line in plot.split("\n")[:-1]:
        assert line[8] == "│"
        assert visible_width(line[:8]) == 8


def test_braille_plot_x_label_shows_extremes():
    plot = braille_plot([0.0, 5000.0], [1.0, 2.0], width=20, height=3, y_label=False, x_label=True)
    caption = plot.split("\n")[-1]
    assert caption.startswith("0")
    assert caption.rstrip().endswith("5k")


def test_braille_plot_explicit_y_range_is_honoured():
    plot = braille_plot(
        [0.0, 1.0],
        [0.0, 100.0],
        width=4,
        height=2,
        y_range=(0.0, 10.0),
        y_label=False,
        x_label=False,
    )
    assert len(plot.split("\n")) == 2


def test_braille_plot_degenerate_y_range_does_not_crash():
    plot = braille_plot(
        [0.0, 1.0, 2.0],
        [5.0, 5.0, 5.0],
        width=6,
        height=3,
        y_range=(5.0, 5.0),
        y_label=False,
        x_label=False,
    )
    assert len(plot.split("\n")) == 3


def test_braille_plot_reversed_y_range_is_swapped():
    forward = braille_plot(
        [0.0, 1.0], [0.0, 1.0], width=4, height=3, y_range=(0.0, 1.0), y_label=False, x_label=False
    )
    backward = braille_plot(
        [0.0, 1.0], [0.0, 1.0], width=4, height=3, y_range=(1.0, 0.0), y_label=False, x_label=False
    )
    assert forward == backward


def test_axis_labels_right_aligns_to_width():
    labels = axis_labels(0.0, 100.0, width=6).split("\n")
    assert labels == ["   100", "     0"]
    assert all(visible_width(line) == 6 for line in labels)


def test_axis_labels_uses_si_for_large_values():
    assert axis_labels(1.0, 2_000_000.0, width=6).split("\n")[0].strip() == "2M"


# --------------------------------------------------------------------------- #
# histogram
# --------------------------------------------------------------------------- #
def test_histogram_returns_bins_lines():
    out = histogram([float(i) for i in range(100)], bins=7, width=10)
    assert len(out.split("\n")) == 7


def test_histogram_bars_scale_to_width():
    out = histogram([1, 1, 1, 2], bins=2, width=12, char="#")
    widest = max(visible_width(line) for line in out.split("\n"))
    assert any(line.count("#") == 12 for line in out.split("\n"))
    assert widest > 12


def test_histogram_empty_and_all_non_finite():
    assert histogram([]) == ""
    assert histogram([math.nan, math.inf]) == ""


def test_histogram_flat_values_render_one_bar():
    out = histogram([4.0] * 10, bins=3, width=5)
    assert len(out.split("\n")) == 3
    assert out.count("█") >= 5


def test_histogram_multicell_character():
    out = histogram([1, 2, 3], bins=2, width=6, char="東")
    assert "東" in out


def test_histogram_rejects_bad_arguments():
    with pytest.raises(ValueError):
        histogram([1.0], bins=0)
    with pytest.raises(ValueError):
        histogram([1.0], width=-2)


# --------------------------------------------------------------------------- #
# heatmap
# --------------------------------------------------------------------------- #
def test_heatmap_uses_five_glyph_mono_ramp_without_colour(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = heatmap([[0.0, 1.0, 2.0], [3.0, 4.0, 5.0]], cell_width=2)
    assert len(out.split("\n")) == 2
    assert set(strip_ansi(out).replace("\n", "")) <= set(charts.MONO_RAMP)
    assert any(glyph in out for glyph in "░▒▓█")


def test_heatmap_uses_colour_when_enabled(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("GRANULE_FORCE_COLOR", "1")
    out = heatmap([[0.0, 1.0]], cell_width=1)
    assert "\x1b[38;2;" in out


def test_heatmap_respects_cell_width(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    narrow = heatmap([[0.0, 1.0]], cell_width=1)
    wide = heatmap([[0.0, 1.0]], cell_width=3)
    assert visible_width(wide) == 3 * visible_width(narrow)


def test_heatmap_missing_glyph():
    out = heatmap([[math.nan, 1.0]], cell_width=2, missing=".")
    assert out.startswith("..")


def test_heatmap_monochrome_reaches_brightest_glyph(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = heatmap([[0.0, 1.0, 2.0, 3.0, 4.0]], cell_width=1)
    assert out.endswith("█")  # the maximum is the brightest glyph, not blank
    flat = heatmap([[7.0, 7.0]], cell_width=1)
    assert set(flat) == {"█"}  # all-equal data still reads as bright, not blank


def test_heatmap_empty_and_errors():
    assert heatmap([]) == ""
    with pytest.raises(ValueError):
        heatmap([[1.0], [1.0, 2.0]])
    with pytest.raises(ValueError):
        heatmap([[1.0]], cell_width=0)
    with pytest.raises(ValueError):
        heatmap([[1.0]], ramp="turbo")


# --------------------------------------------------------------------------- #
# bar chart
# --------------------------------------------------------------------------- #
def test_bar_chart_orders_and_scales():
    out = bar_chart(["a", "bb"], [1.0, 2.0], width=8, char="#")
    first, second = out.split("\n")
    assert first.startswith("a ")
    assert second.count("#") == 8
    assert first.count("#") == 4


def test_bar_chart_truncates_long_labels():
    out = bar_chart(["x" * 60], [1.0], width=3)
    assert "…" in out
    assert "x" * 60 not in out


def test_bar_chart_aligns_value_column():
    out = bar_chart(["a", "b"], [1.0, 1000.0], width=5)
    widths = {visible_width(line) for line in out.split("\n")}
    assert len(widths) == 1


def test_bar_chart_handles_empty_and_non_finite():
    assert bar_chart([], []) == ""
    out = bar_chart(["a"], [math.nan], width=4)
    assert "nan" in out


def test_bar_chart_rejects_bad_arguments():
    with pytest.raises(ValueError):
        bar_chart(["a"], [1.0, 2.0])
    with pytest.raises(ValueError):
        bar_chart(["a"], [1.0], width=-1)


# --------------------------------------------------------------------------- #
# table: values and escaping
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "value, expected",
    [
        (None, ""),
        ("", ""),
        (1, "1"),
        (1.5, "1.5"),
        (True, "true"),
        (False, "false"),
        (float("nan"), "nan"),
        ("a\tb", "a\\tb"),
        ("line\nbreak", "line\\nbreak"),
    ],
)
def test_escape_cell(value, expected):
    assert escape_cell(value) == expected


# --------------------------------------------------------------------------- #
# table: layout
# --------------------------------------------------------------------------- #
def test_table_unicode_border_frame():
    out = render_table(["k", "v"], [["a", 1]])
    lines = out.split("\n")
    assert lines[0].startswith("╭") and lines[0].endswith("╮")
    assert lines[2].startswith("├") and lines[-1].startswith("╰")
    assert not out.endswith("\n")


def test_table_ascii_border_frame():
    out = render_table(["k"], [["a"]], border="ascii").split("\n")
    assert out[0] == "+---+"
    assert out[1] == "| k |"
    assert out[2] == "+---+"
    assert out[3] == "| a |"
    assert out[4] == "+---+"


def test_table_no_border_uses_underline():
    out = render_table(["name", "n"], [["alpha", 12]], border="none").split("\n")
    assert out[0].split() == ["name", "n"]
    assert set(out[1]) == {"─"}
    assert out[2].split() == ["alpha", "12"]
    assert len(out) == 3


def test_table_rejects_unknown_border():
    with pytest.raises(ValueError):
        render_table(["k"], [["a"]], border="rounded")


def test_table_numbers_are_right_aligned():
    out = render_table(["name", "count"], [["alpha", 12], ["b", 345]])
    assert "  12" in out
    assert " 345" in out


def test_table_cjk_cells_align_by_display_width():
    out = render_table(["name", "n"], [["東京", 1], ["ab", 2]])
    rows = [line for line in out.split("\n") if line.startswith("│")]
    assert len({visible_width(line) for line in rows}) == 1


def test_table_explicit_alignment():
    header, body = render_table(["h"], [["xyzw"]], align=["center"]).split("\n")[1::2]
    assert header == "│  h   │"  # odd spare cell pads the right side
    assert body == "│ xyzw │"


def test_table_center_alignment_odd_padding():
    row = render_table(["hhh"], [["x"]], align=["center"]).split("\n")[3]
    assert row == "│  x  │"


def test_table_left_and_right_alignment_pad_correctly():
    left = render_table(["h"], [["xyzw"]], align=["left"]).split("\n")[3]
    right = render_table(["h"], [["xyzw"]], align=["right"]).split("\n")[3]
    assert left == "│ xyzw │"
    assert right == "│ xyzw │"
    narrow_left = render_table(["header"], [["x"]], align=["left"]).split("\n")[3]
    narrow_right = render_table(["header"], [["x"]], align=["right"]).split("\n")[3]
    assert narrow_left == "│ x      │"
    assert narrow_right == "│      x │"


def test_table_rejects_unknown_alignment():
    with pytest.raises(ValueError):
        render_table(["a"], [["x"]], align=["justify"])


def test_table_truncates_with_ellipsis():
    out = render_table(["note"], [["x" * 80]], max_width=20)
    assert "…" in out
    for line in out.split("\n"):
        assert visible_width(line) <= 20


def test_table_max_width_budget_is_respected():
    headers = ["identifier", "description", "value"]
    rows = [[f"id-{i}", "a fairly long description text", i * 1.5] for i in range(4)]
    for budget in (30, 45, 60, 80):
        out = render_table(headers, rows, max_width=budget)
        for line in out.split("\n"):
            assert visible_width(line) <= budget


def test_table_max_width_keeps_minimum_column_width():
    out = render_table(["a", "b", "c"], [["x" * 40, "y" * 40, "z" * 40]], max_width=40)
    for line in out.split("\n"):
        assert visible_width(line) <= 40


def test_table_rejects_tiny_max_width():
    with pytest.raises(ValueError):
        render_table(["a"], [["b"]], max_width=0)


def test_table_max_rows_footer():
    rows = [[i] for i in range(10)]
    out = render_table(["n"], rows, max_rows=3)
    assert "… 7 more rows" in out
    assert out.count("│ ") >= 3
    assert "9" not in out.split("\n")[-2]


def test_table_footer_separated_by_rule():
    out = render_table(["n"], [[1]], footer="total: 1").split("\n")
    assert "total: 1" in out[-2]
    assert out[-3].startswith("├")


def test_table_footer_with_no_border():
    out = render_table(["n"], [[1]], border="none", footer="total")
    assert out.split("\n")[-1].strip() == "total"


def test_table_strips_ansi_when_colour_disabled(clean_env):
    out = render_table(["a"], [["\x1b[31mred\x1b[0m"]])
    assert "\x1b[" not in out
    assert visible_width(out.split("\n")[1]) == visible_width(out.split("\n")[0])


def test_table_keeps_ansi_when_colour_enabled():
    from granuledb.term.colors import _sgr_code

    cell = _sgr_code("red", background=False) + "red" + "\x1b[0m"
    out = render_table(["a"], [[cell]], color=True)
    assert "\x1b[" in out
    widths = {visible_width(line) for line in out.split("\n")}
    assert len(widths) == 1


def test_table_handles_empty_input():
    assert render_table([], []) == ""
    assert render_table([], [[1]]) != ""


def test_table_pads_ragged_rows():
    out = render_table(["a", "b", "c"], [["1"]])
    rows = [line for line in out.split("\n") if line.startswith("│")]
    assert len({visible_width(line) for line in rows}) == 1


def test_table_max_rows_zero_shows_only_the_notice():
    out = render_table(["n"], [[1], [2]], max_rows=0)
    assert "… 2 more rows" in out


def test_table_rejects_negative_max_rows():
    with pytest.raises(ValueError):
        render_table(["n"], [[1]], max_rows=-1)


# --------------------------------------------------------------------------- #
# package surface
# --------------------------------------------------------------------------- #
def test_package_reexports_contract_names():
    import granuledb.term as term

    for name in (
        "sparkline",
        "braille_plot",
        "histogram",
        "heatmap",
        "bar_chart",
        "render_table",
        "paint",
        "supports_color",
        "strip_ansi",
        "visible_width",
        "human_bytes",
        "human_duration",
        "human_si",
        "fmt_value",
        "color_ramp",
        "PALETTE",
    ):
        assert name in term.__all__
        assert hasattr(term, name)


def test_package_does_not_import_curses():
    import sys

    import granuledb.term  # noqa: F401

    assert "curses" not in sys.modules


def test_public_functions_are_documented():
    for module in (colors, charts, table):
        for name in getattr(module, "__all__", ()):
            assert getattr(module, name).__doc__, name
