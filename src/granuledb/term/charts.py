"""Pure text charts: sparklines, braille plots, histograms, heatmaps, bar charts.

Every function returns a string and writes nothing: no printing, no curses, no tty
configuration.  Widths are always measured in display cells (``visible_width``), so
East-Asian characters and pre-painted ANSI cells never break the grid.

The braille plot uses the standard 2x4 dot cell::

    dot (0,0)=0x01  dot (1,0)=0x08
    dot (0,1)=0x02  dot (1,1)=0x10
    dot (0,2)=0x04  dot (1,2)=0x20
    dot (0,3)=0x40  dot (1,3)=0x80

so a cell's codepoint is ``0x2800`` plus the sum of its set dots.  Resolution is
therefore ``2*width`` dot columns by ``4*height`` dot rows.

>>> sparkline([0, 1, 2, 3], width=4)
'▁▃▆█'
>>> len(braille_plot([0, 1, 2, 3], [0, 1, 4, 9], width=20, height=6,
...                  y_label=False, x_label=False).split("\\n"))
6
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from .colors import fmt_value, human_si, paint, visible_width

__all__ = [
    "axis_labels",
    "bar_chart",
    "braille_plot",
    "heatmap",
    "histogram",
    "sparkline",
]

#: Sparkline glyphs from lowest to highest.
SPARK_LEVELS = "▁▂▃▄▅▆▇█"

#: Braille dot bits indexed ``[row_in_cell][column_in_cell]``.
DOT_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

#: Monochrome heat ramp from cold to hot, used when colour is unavailable.
MONO_RAMP = " ░▒▓█"


# --------------------------------------------------------------------------- #
# small numeric helpers
# --------------------------------------------------------------------------- #
def _finite(values: Iterable[float]) -> list[float]:
    """Return only the finite members of ``values`` as floats."""
    out: list[float] = []
    for value in values:
        number = float(value)
        if math.isfinite(number):
            out.append(number)
    return out


def _format_tick(value: float, *, width: int = 12) -> str:
    """Format one axis number compactly and right-align it to ``width`` cells."""
    number = float(value)
    if not math.isfinite(number):
        text = fmt_value(number)
    elif number == 0.0:
        text = "0"
    elif abs(number) >= 1000.0:
        text = human_si(number)
    else:
        text = fmt_value(number)
    if visible_width(text) > width:
        text = "%.3g" % (number,)
    if visible_width(text) > width:
        text = "%.1g" % (number,)
    if visible_width(text) > width:
        text = text[:width] if width > 0 else ""
    pad = width - visible_width(text)
    return " " * pad + text if pad > 0 else text


def axis_labels(low: float, high: float, *, width: int = 12) -> str:
    """Render a two-row axis caption: the high value above the low value.

    Each row is right-aligned to exactly ``width`` display cells, which is what
    :func:`braille_plot` needs for a stable left gutter.

    >>> axis_labels(0, 100, width=6)
    '   100\\n     0'
    >>> axis_labels(1.0, 2_000_000.0, width=6)
    '    2M\\n     1'
    """
    if width < 0:
        width = 0
    return "%s\n%s" % (_format_tick(high, width=width), _format_tick(low, width=width))


def _pad_right(text: str, width: int) -> str:
    """Pad ``text`` on the right to ``width`` display cells (clip when longer)."""
    current = visible_width(text)
    if current > width:
        from .colors import _clip_text  # local import keeps this module cheap

        return _clip_text(text, width)
    return text + " " * (width - current)


# --------------------------------------------------------------------------- #
# sparkline
# --------------------------------------------------------------------------- #
def sparkline(
    values: Sequence[float],
    *,
    width: int | None = None,
    empty: str = " ",
) -> str:
    """Render ``values`` as a one-line sparkline of block glyphs.

    ``width`` clips the series to that many cells: longer series are averaged into
    ``width`` buckets (keeping the whole trend visible), shorter ones render one
    glyph per sample.  Non-finite samples are drawn as ``empty``.  No trailing
    newline.

    >>> sparkline([0.0, 1.0, 2.0, 3.0])
    '▁▃▆█'
    >>> sparkline([], width=5) == " "
    True
    """
    if width is not None and width < 0:
        raise ValueError("width must be >= 0, got %r" % (width,))
    numbers = [float(v) for v in values]
    if width is not None and width < len(numbers):
        if width == 0:
            return empty
        numbers = _bucket_means(numbers, width)
    if not numbers:
        return empty
    finite = [v for v in numbers if math.isfinite(v)]
    if not finite:
        return empty * len(numbers)
    low = min(finite)
    high = max(finite)
    span = high - low
    out: list[str] = []
    for value in numbers:
        if not math.isfinite(value):
            out.append(empty)
            continue
        if span <= 0.0:
            index = len(SPARK_LEVELS) // 2
        else:
            index = int(round((value - low) / span * (len(SPARK_LEVELS) - 1)))
            index = min(len(SPARK_LEVELS) - 1, max(0, index))
        out.append(SPARK_LEVELS[index])
    return "".join(out)


def _bucket_means(values: Sequence[float], width: int) -> list[float]:
    """Average ``values`` into ``width`` contiguous buckets (non-finite ignored)."""
    count = len(values)
    result: list[float] = []
    for bucket in range(width):
        start = bucket * count // width
        end = (bucket + 1) * count // width
        window = [v for v in values[start:end] if math.isfinite(v)]
        if window:
            result.append(sum(window) / len(window))
        elif start < end:
            result.append(float("nan"))
        else:
            result.append(float("nan"))
    return result


# --------------------------------------------------------------------------- #
# braille plot
# --------------------------------------------------------------------------- #
def _normalise_range(
    series: Sequence[float],
    y_range: tuple[float, float] | None,
) -> tuple[float, float]:
    """Pick a (low, high) y range, padding degenerate ranges symmetrically."""
    if y_range is not None:
        low, high = float(y_range[0]), float(y_range[1])
        if math.isnan(low) or math.isnan(high):
            low, high = 0.0, 1.0
        if high < low:
            low, high = high, low
        if high > low and math.isfinite(low) and math.isfinite(high):
            return low, high
        base = abs(low) if math.isfinite(low) else 1.0
        pad = base * 0.05 if base > 0.0 else 1.0
        return low - pad, low + pad
    finite = _finite(series)
    if not finite:
        return 0.0, 1.0
    low = min(finite)
    high = max(finite)
    if high > low:
        return low, high
    base = abs(low)
    pad = base * 0.05 if base > 0.0 else 1.0
    return low - pad, low + pad


def _plot_points(
    values: Sequence[float],
    dot_cols: int,
    dot_rows: int,
    low: float,
    high: float,
) -> list[tuple[int, int] | None]:
    """Map every sample to a dot coordinate, ``None`` for unplottable samples."""
    count = len(values)
    span = high - low
    points: list[tuple[int, int] | None] = []
    for index, value in enumerate(values):
        number = float(value)
        if not math.isfinite(number):
            points.append(None)
            continue
        if count > 1:
            dot_x = int(round(index * (dot_cols - 1) / (count - 1)))
        else:
            dot_x = (dot_cols - 1) // 2
        dot_x = min(dot_cols - 1, max(0, dot_x))
        if span <= 0.0:
            dot_y = (dot_rows - 1) // 2
        else:
            norm = (number - low) / span
            norm = min(1.0, max(0.0, norm))
            dot_y = (dot_rows - 1) - int(round(norm * (dot_rows - 1)))
        dot_y = min(dot_rows - 1, max(0, dot_y))
        points.append((dot_x, dot_y))
    return points


def _bresenham(
    start: tuple[int, int],
    end: tuple[int, int],
    dots: set[tuple[int, int]],
) -> None:
    """Mark every dot on the Bresenham line from ``start`` to ``end``."""
    x0, y0 = start
    x1, y1 = end
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    step_x = 1 if x0 < x1 else -1
    step_y = 1 if y0 < y1 else -1
    error = dx + dy
    while True:
        dots.add((x0, y0))
        if x0 == x1 and y0 == y1:
            return
        doubled = 2 * error
        if doubled >= dy:
            error += dy
            x0 += step_x
        if doubled <= dx:
            error += dx
            y0 += step_y


def _render_cells(
    dots: set[tuple[int, int]],
    width: int,
    height: int,
) -> list[str]:
    """Turn a dot set into ``height`` rows of braille characters."""
    rows: list[str] = []
    for row in range(height):
        chars: list[str] = []
        for col in range(width):
            bits = 0
            for sub_row in range(4):
                dot_y = row * 4 + sub_row
                for sub_col in range(2):
                    dot_x = col * 2 + sub_col
                    if (dot_x, dot_y) in dots:
                        bits |= DOT_BITS[sub_row][sub_col]
            chars.append(chr(0x2800 + bits))
        rows.append("".join(chars))
    return rows


def braille_plot(
    xs: Sequence[float],
    ys: Sequence[float],
    *,
    width: int = 72,
    height: int = 16,
    style: str = "line",
    y_range: tuple[float, float] | None = None,
    y_label: bool = True,
    x_label: bool = True,
) -> str:
    """Draw ``ys`` against ``xs`` as a braille plot.

    Always returns exactly ``height`` lines joined by ``"\\n"`` (no trailing
    newline), as the contract requires.  ``x_label=True`` names the extreme x values
    on the last line; that caption consumes one of the ``height`` lines, so the dot
    grid is ``height - 1`` cells tall (``height`` when the caption is off, or when
    ``height == 1`` leaves no room for both).  ``y_label=True`` prefixes every line
    with an 8-cell axis gutter and a ``│`` separator.

    ``style`` is one of ``"line"`` (Bresenham joins successive samples),
    ``"area"`` (the same outline filled down to the baseline), ``"dots"`` (isolated
    samples) or ``"bars"`` (one cell column per bucket, filled to the bucket mean).
    Non-finite values are skipped and never joined across.  All-equal data plots a
    flat line at mid-height.

    >>> plot = braille_plot(range(8), [0, 1, 4, 9, 16, 25, 36, 49], width=16,
    ...                     height=6, y_label=False, x_label=False)
    >>> len(plot.split("\\n"))
    6
    >>> labelled = braille_plot(range(8), [0, 1, 4, 9, 16, 25, 36, 49], width=16,
    ...                         height=6, y_label=False, x_label=True)
    >>> len(labelled.split("\\n"))
    6
    """
    if style not in ("line", "area", "dots", "bars"):
        raise ValueError("style must be line, area, dots or bars, got %r" % (style,))
    if width < 1:
        raise ValueError("width must be >= 1, got %r" % (width,))
    if height < 1:
        raise ValueError("height must be >= 1, got %r" % (height,))
    values = [float(v) for v in ys]
    if xs is not None and len(xs) != len(values):
        raise ValueError("xs and ys must have the same length (%d != %d)" % (len(xs), len(values)))
    # The x caption shares the block: it takes the last line, and the dot grid
    # keeps the rest so the function still returns exactly ``height`` lines.
    show_caption = x_label and height > 1
    plot_height = height - 1 if show_caption else height
    dot_cols = 2 * width
    dot_rows = 4 * plot_height
    low, high = _normalise_range(values, y_range)
    dots: set[tuple[int, int]] = set()

    if style == "bars":
        buckets = _bucket_means(values, width)
        for bucket, mean in enumerate(buckets):
            if not math.isfinite(mean):
                continue
            norm = 0.0 if high <= low else (mean - low) / (high - low)
            norm = min(1.0, max(0.0, norm))
            top = (dot_rows - 1) - int(round(norm * (dot_rows - 1)))
            for dot_x in (bucket * 2, bucket * 2 + 1):
                for dot_y in range(top, dot_rows):
                    dots.add((dot_x, dot_y))
    else:
        points = _plot_points(values, dot_cols, dot_rows, low, high)
        if style == "dots":
            for point in points:
                if point is not None:
                    dots.add(point)
        else:
            previous: tuple[int, int] | None = None
            for point in points:
                if point is None:
                    previous = None
                    continue
                dots.add(point)
                if style == "line" and previous is not None:
                    _bresenham(previous, point, dots)
                previous = point
            if style == "area":
                _fill_down(dots, dot_rows, dot_cols)

    rows = _render_cells(dots, width, plot_height)

    if y_label:
        gutter = 8
        lines = []
        for row, body in enumerate(rows):
            if plot_height == 1:
                value = high
            else:
                value = high - (high - low) * row / (plot_height - 1)
            lines.append(_format_tick(value, width=gutter) + "│" + body)
        rows = lines

    if show_caption:
        label_line = _x_label_line(xs, width, gutter=8 if y_label else 0)
        rows.append(label_line)
    return "\n".join(rows)


def _fill_down(
    dots: set[tuple[int, int]],
    dot_rows: int,
    dot_cols: int,
) -> None:
    """Fill every plotted dot column from its highest dot down to the baseline."""
    topmost: dict[int, int] = {}
    for dot_x, dot_y in dots:
        current = topmost.get(dot_x)
        if current is None or dot_y < current:
            topmost[dot_x] = dot_y
    for dot_x, top in topmost.items():
        for dot_y in range(top, dot_rows):
            dots.add((dot_x, dot_y))


def _x_label_line(xs: Sequence[float], width: int, *, gutter: int) -> str:
    """Build the caption line holding the smallest and largest x values."""
    prefix = " " * gutter + (" " if gutter else "")
    finite = _finite(xs)
    if not finite or width <= 0:
        return prefix + " " * width
    low_text = _x_tick(min(finite))
    high_text = _x_tick(max(finite))
    if low_text == high_text:
        high_text = ""
    room = width - visible_width(high_text)
    if visible_width(low_text) > room:
        low_text = ""
    middle = " " * max(0, width - visible_width(low_text) - visible_width(high_text))
    return prefix + low_text + middle + high_text


def _x_tick(value: float) -> str:
    """Format one x axis value, preferring SI for thousands and science above."""
    number = float(value)
    if not math.isfinite(number):
        return fmt_value(number)
    if number == 0.0:
        return "0"
    if 1e3 <= abs(number) < 1e6:
        return human_si(number)
    return fmt_value(number)


# --------------------------------------------------------------------------- #
# histogram
# --------------------------------------------------------------------------- #
def histogram(
    values: Sequence[float],
    *,
    bins: int = 20,
    width: int = 40,
    char: str = "█",
) -> str:
    """Bucket ``values`` into ``bins`` equal-width bins and draw them top-down.

    Each line is a right-aligned count followed by a bar scaled to ``width`` cells;
    the bin with the most samples always fills the bar width.  Non-finite samples
    are ignored.  Returns ``""`` when nothing is plottable.

    >>> print(histogram([1, 1, 2, 3], bins=3, width=4, char="#"))
       1 ##
       1 ##
       2 ####
    """
    if bins < 1:
        raise ValueError("bins must be >= 1, got %r" % (bins,))
    if width < 0:
        raise ValueError("width must be >= 0, got %r" % (width,))
    finite = _finite(values)
    if not finite:
        return ""
    low = min(finite)
    high = max(finite)
    if high <= low:
        high = low + 1.0
        low = low - 1.0
    span = high - low
    counts = [0] * bins
    for value in finite:
        index = int((value - low) / span * bins)
        if index >= bins:
            index = bins - 1
        elif index < 0:
            index = 0
        counts[index] += 1
    peak = max(counts)
    cell = char if char else "█"
    cell_cells = max(1, visible_width(cell))
    count_width = max(len(str(peak)), 4)
    lines: list[str] = []
    for index in range(bins - 1, -1, -1):
        count = counts[index]
        fill = int(round(count / peak * width)) if peak else 0
        bar = ""
        if fill:
            repeats = max(1, fill // cell_cells)
            bar = cell * repeats
            current = visible_width(bar)
            if current < fill:
                bar += " " * (fill - current)
        lines.append("%*d %s" % (count_width, count, bar.rstrip() if char != " " else bar))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# heatmap
# --------------------------------------------------------------------------- #
def heatmap(
    rows: Sequence[Sequence[float]],
    *,
    cell_width: int = 2,
    ramp: str = "viridis",
    missing: str = " ",
) -> str:
    """Render a numeric grid as coloured 2-cell blocks.

    With colour enabled each cell is painted with :func:`~.colors.ramp_color`;
    otherwise the value's quintile selects one of ``" ░▒▓█"`` so the shape still
    reads in monochrome.  Non-finite entries render as ``missing``.  Raises
    ``ValueError`` when a row length or the ramp name is invalid.

    >>> len(heatmap([[0, 1, 2], [3, 4, 5]], cell_width=2).split("\\n"))
    2
    """
    from .colors import _color_enabled, ramp_color

    if cell_width < 1:
        raise ValueError("cell_width must be >= 1, got %r" % (cell_width,))
    if ramp not in ("viridis", "plasma", "cool", "heat"):
        raise ValueError("unknown colour ramp %r" % (ramp,))
    if not rows:
        return ""
    widths = {len(row) for row in rows}
    if len(widths) > 1:
        raise ValueError("every heatmap row must have the same length")
    values = [float(v) for row in rows for v in row]
    finite = [v for v in values if math.isfinite(v)]
    if finite:
        low = min(finite)
        high = max(finite)
    else:
        low = high = 0.0
    ordered = sorted(finite)
    thresholds = (
        [ordered[min(len(ordered) - 1, int(len(ordered) * q))] for q in (0.2, 0.4, 0.6, 0.8)]
        if ordered
        else [0.0, 0.0, 0.0, 0.0]
    )
    colourful = _color_enabled()
    block = "█"
    out_rows: list[str] = []
    for row in rows:
        cells: list[str] = []
        for raw in row:
            value = float(raw)
            if not math.isfinite(value):
                cells.append(missing * cell_width)
                continue
            if colourful:
                if high > low:
                    position = (value - low) / (high - low)
                else:
                    position = 0.5
                glyph = paint(block, fg=ramp_color(position, scheme=ramp))
                cells.append(glyph * cell_width)
            else:
                # ``>=`` so the dataset maximum reaches the brightest glyph and an
                # all-equal grid is uniformly bright rather than uniformly blank.
                rank = 0
                for threshold in thresholds:
                    if value >= threshold:
                        rank += 1
                cells.append(MONO_RAMP[rank] * cell_width)
        out_rows.append("".join(cells))
    return "\n".join(out_rows)


# --------------------------------------------------------------------------- #
# bar chart
# --------------------------------------------------------------------------- #
def bar_chart(
    labels: Sequence[str],
    values: Sequence[float],
    *,
    width: int = 40,
    char: str = "█",
) -> str:
    """Horizontal bar chart: label, scaled bar, value.

    Labels are left-aligned in a common column and truncated with ``…`` when they
    exceed 24 cells; bars are scaled to the largest absolute value so the widest
    bar fills ``width``.  Non-finite values get no bar.

    >>> print(bar_chart(["a", "bb"], [1.0, 2.0], width=4, char="#"))
    a   ##   1
    bb  #### 2
    """
    if len(labels) != len(values):
        raise ValueError(
            "labels and values must have the same length (%d != %d)" % (len(labels), len(values))
        )
    if width < 0:
        raise ValueError("width must be >= 0, got %r" % (width,))
    if not labels:
        return ""
    numbers = [float(v) for v in values]
    finite = [abs(v) for v in numbers if math.isfinite(v)]
    scale = max(finite) if finite else 0.0
    label_cell = max(1, min(24, max(visible_width(str(text)) for text in labels)))
    value_texts = [fmt_value(v) for v in numbers]
    value_cell = max(visible_width(text) for text in value_texts)
    cell = char if char else "█"
    cell_cells = max(1, visible_width(cell))
    lines: list[str] = []
    for label, number, text in zip(labels, numbers, value_texts):
        name = _pad_right(str(label), label_cell)
        if not math.isfinite(number) or scale <= 0.0:
            bar = ""
        else:
            fill = int(round(abs(number) / scale * width))
            repeats = fill // cell_cells
            bar = cell * repeats
            bar += " " * (fill - visible_width(bar))
        lines.append("%s  %s %s" % (name, _pad_right(bar, width), text.rjust(value_cell)))
    return "\n".join(line.rstrip() for line in lines)
