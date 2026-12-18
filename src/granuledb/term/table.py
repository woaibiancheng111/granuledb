"""Fixed-width text tables with box-drawing borders.

``render_table`` is the only public entry point: it measures every cell with
:func:`~.colors.visible_width` (never ``len``) so CJK headers line up with ASCII
numbers, widens the frame when a footer or overflow notice needs the room, and
shrinks columns proportionally when a ``max_width`` budget is given.

>>> print(render_table(["name", "n"], [["alpha", 12], ["東京", 345]]))
╭───────┬─────╮
│ name  │   n │
├───────┼─────┤
│ alpha │  12 │
│ 東京  │ 345 │
╰───────┴─────╯
"""

from __future__ import annotations

import re
from typing import Sequence

from .colors import _ANSI_RE, _clip_text, fmt_value, strip_ansi, visible_width

__all__ = ["MIN_COLUMN_WIDTH", "escape_cell", "render_table"]

#: Narrowest content width a column may shrink to when ``max_width`` is enforced.
MIN_COLUMN_WIDTH = 6

_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")

_CONTROL_MAP = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\x00": "\\0",
}

_UNICODE_BORDER = {
    "top_left": "╭",
    "top_mid": "┬",
    "top_right": "╮",
    "mid_left": "├",
    "mid_mid": "┼",
    "mid_right": "┤",
    "bot_left": "╰",
    "bot_mid": "┴",
    "bot_right": "╯",
    "horiz": "─",
    "vert": "│",
}

_ASCII_BORDER = {
    "top_left": "+",
    "top_mid": "+",
    "top_right": "+",
    "mid_left": "+",
    "mid_mid": "+",
    "mid_right": "+",
    "bot_left": "+",
    "bot_mid": "+",
    "bot_right": "+",
    "horiz": "-",
    "vert": "|",
}


def escape_cell(value: object) -> str:
    """Convert one arbitrary cell value into single-line display text.

    ``None`` becomes an empty cell, floats go through :func:`~.colors.fmt_value`
    (so ``1e9`` reads ``1.234e+09`` and ``nan`` reads ``nan``), integers stay exact,
    and newlines/tabs/NUL are replaced with visible escapes so a value can never
    break the row grid.  ANSI sequences already present are copied through
    untouched, so a pre-painted cell survives and still measures correctly.

    >>> escape_cell(None)
    ''
    >>> escape_cell(1.5)
    '1.5'
    >>> escape_cell("a\\tb")
    'a\\\\tb'
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return fmt_value(value)
    if isinstance(value, int):
        return str(value)
    text = str(value)
    out: list[str] = []
    index = 0
    while index < len(text):
        match = _ANSI_RE.match(text, index)
        if match is not None:
            out.append(match.group())
            index = match.end()
            continue
        ch = text[index]
        index += 1
        escaped = _CONTROL_MAP.get(ch)
        if escaped is not None:
            out.append(escaped)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\x%02x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def _is_numeric(text: str) -> bool:
    """True when ``text`` is a plain number (drives automatic right alignment)."""
    return bool(_NUMERIC_RE.match(text.strip()))


def _auto_align(body: Sequence[Sequence[str]], columns: int) -> list[str]:
    """Right-align columns whose every non-empty body cell is numeric."""
    modes: list[str] = []
    for index in range(columns):
        filled = [row[index] for row in body if row[index].strip()]
        if filled and all(_is_numeric(cell) for cell in filled):
            modes.append("right")
        else:
            modes.append("left")
    return modes


def _align_cell(text: str, width: int, mode: str) -> str:
    """Fit ``text`` into ``width`` cells using ``mode`` alignment."""
    if visible_width(text) > width:
        text = _clip_text(text, width)
    pad = width - visible_width(text)
    if pad <= 0:
        return text
    if mode == "right":
        return " " * pad + text
    if mode == "center":
        left = pad // 2
        return " " * left + text + " " * (pad - left)
    return text + " " * pad


def _grow_widths(widths: Sequence[int], target: int) -> list[int]:
    """Add cells round-robin to the widest columns until they sum to ``target``."""
    result = list(widths)
    if not result:
        return result
    while sum(result) < target:
        widest = max(range(len(result)), key=lambda i: result[i])
        result[widest] += 1
    return result


def _fit_widths(widths: Sequence[int], budget: int) -> list[int]:
    """Shrink ``widths`` proportionally until they sum to at most ``budget``."""
    result = list(widths)
    excess = sum(result) - max(0, budget)
    if excess <= 0 or not result:
        return result
    shrinkable = [max(0, width - MIN_COLUMN_WIDTH) for width in result]
    capacity = sum(shrinkable)
    if capacity <= 0:
        return result
    take = min(excess, capacity)
    remaining = take
    for index, room in enumerate(shrinkable):
        if remaining <= 0:
            break
        share = int(round(take * room / capacity))
        share = min(share, room, remaining)
        result[index] -= share
        remaining -= share
    while remaining > 0:
        candidates = [i for i, width in enumerate(result) if width > MIN_COLUMN_WIDTH]
        if not candidates:
            break
        widest = max(candidates, key=lambda i: result[i])
        result[widest] -= 1
        remaining -= 1
    return result


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    align: Sequence[str] | None = None,
    max_width: int | None = None,
    border: str = "unicode",
    max_rows: int | None = None,
    footer: str | None = None,
    color: bool = False,
) -> str:
    """Render ``rows`` as an aligned, bordered text table.

    ``align`` gives one of ``"left"``/``"right"``/``"center"`` per column; when it is
    omitted, columns whose every non-empty body cell looks numeric are right-aligned
    and the rest are left-aligned.  ``max_width`` bounds the whole line: the widest
    columns shrink proportionally, never below :data:`MIN_COLUMN_WIDTH` content
    cells.  ``max_rows`` replaces the surplus rows with a ``… N more rows`` line, and
    ``footer`` adds one spanning row separated by a rule.  Both spanning rows widen
    the frame when they need the room.  With ``color=False`` any ANSI already present
    in the data is stripped so widths stay exact; ``color=True`` keeps it.

    Returns text without a trailing newline; no headers and no rows yield ``""``.

    >>> print(render_table(["k", "v"], [["a", 1]]))
    ╭───┬───╮
    │ k │ v │
    ├───┼───┤
    │ a │ 1 │
    ╰───┴───╯
    """
    if border not in ("unicode", "ascii", "none"):
        raise ValueError("border must be unicode, ascii or none, got %r" % (border,))
    if max_rows is not None and max_rows < 0:
        raise ValueError("max_rows must be >= 0, got %r" % (max_rows,))
    if max_width is not None and max_width < 1:
        raise ValueError("max_width must be >= 1, got %r" % (max_width,))

    def cell(value: object) -> str:
        text = escape_cell(value)
        return text if color else strip_ansi(text)

    header_cells = [cell(value) for value in headers]
    body = [[cell(value) for value in row] for row in rows]
    sizes = [len(header_cells)] + [len(row) for row in body]
    columns = max(sizes) if sizes else 0
    if columns == 0:
        return ""

    header_cells += [""] * (columns - len(header_cells))
    body = [list(row) + [""] * (columns - len(row)) for row in body]

    widths = [visible_width(header_cells[index]) for index in range(columns)]
    for row in body:
        for index in range(columns):
            widths[index] = max(widths[index], visible_width(row[index]))
    widths = [max(1, width) for width in widths]

    if align is None:
        modes = _auto_align(body, columns)
    else:
        modes = list(align)
        for mode in modes:
            if mode not in ("left", "right", "center"):
                raise ValueError("align must be left, right or center, got %r" % (mode,))
        modes += ["left"] * (columns - len(modes))
        modes = modes[:columns]

    boxed = border != "none"
    chars = _UNICODE_BORDER if border == "unicode" else _ASCII_BORDER if boxed else {}

    shown = body
    hidden = 0
    if max_rows is not None and len(body) > max_rows:
        shown = body[:max_rows]
        hidden = len(body) - max_rows

    notice = cell("… %d more rows" % hidden) if hidden else None
    footer_text = cell(footer) if footer is not None else None
    spans = [text for text in (notice, footer_text) if text is not None]

    # A spanning row may need more room than the columns do: widen the frame.
    if spans:
        needed = max(visible_width(text) for text in spans)
        fixed = 2 * (columns - 1) if not boxed else 2 * columns - 2
        if sum(widths) + fixed < needed:
            widths = _grow_widths(widths, needed - fixed)

    overhead = (3 * columns + 1) if boxed else (2 * (columns - 1))
    if max_width is not None:
        widths = _fit_widths(widths, max_width - overhead)

    inner = (sum(widths) + 2 * columns) if boxed else (sum(widths) + 2 * (columns - 1))
    span_area = inner - 2 if boxed else inner

    def row_text(cells: Sequence[str]) -> str:
        padded = [_align_cell(cells[i], widths[i], modes[i]) for i in range(columns)]
        if not boxed:
            return "  ".join(padded)
        return chars["vert"] + chars["vert"].join(" %s " % text for text in padded) + chars["vert"]

    def rule(kind: str) -> str:
        segments = [chars["horiz"] * (widths[i] + 2) for i in range(columns)]
        return chars[kind + "_left"] + chars[kind + "_mid"].join(segments) + chars[kind + "_right"]

    def spanning(text: str) -> str:
        if visible_width(text) > span_area:
            text = _clip_text(text, max(1, span_area))
        if not boxed:
            return _align_cell(text, span_area, "left").rstrip()
        return chars["vert"] + " " + _align_cell(text, span_area, "left") + " " + chars["vert"]

    lines: list[str] = []
    if boxed:
        lines.append(rule("top"))
    lines.append(row_text(header_cells))
    lines.append(rule("mid") if boxed else "─" * inner)

    for row in shown:
        lines.append(row_text(row))
    if notice is not None:
        lines.append(spanning(notice))
    if footer_text is not None:
        if boxed:
            lines.append(rule("mid"))
        lines.append(spanning(footer_text))
    if boxed:
        lines.append(rule("bot"))
    return "\n".join(lines)
