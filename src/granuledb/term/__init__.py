"""Terminal rendering helpers for GranuleDB: colour, formatting, charts, tables.

Pure string producers only — nothing here prints, configures a tty or imports
``curses``, so the package works identically on Linux, macOS and Windows.

>>> sparkline([1, 4, 2, 8])
'▁▄▂█'
>>> print(render_table(["metric", "value"], [["rows", 1200]]))
╭────────┬───────╮
│ metric │ value │
├────────┼───────┤
│ rows   │  1200 │
╰────────┴───────╯
"""

from __future__ import annotations

from .charts import axis_labels, bar_chart, braille_plot, heatmap, histogram, sparkline
from .colors import (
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
from .table import escape_cell, render_table

__all__ = [
    "PALETTE",
    "axis_labels",
    "bar_chart",
    "braille_plot",
    "color_ramp",
    "escape_cell",
    "fmt_value",
    "heatmap",
    "histogram",
    "human_bytes",
    "human_duration",
    "human_si",
    "paint",
    "ramp_color",
    "render_table",
    "sparkline",
    "strip_ansi",
    "supports_color",
    "visible_width",
]
