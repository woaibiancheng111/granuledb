"""ANSI colour helpers and human-readable formatting for terminal output.

Everything in this module is a pure string helper: nothing is printed, no stream is
written to, and ``curses`` is never imported (this package must import cleanly on
Windows).  Colour output is controlled by :func:`supports_color`, which follows the
`no-color.org <https://no-color.org>`_ convention: ``NO_COLOR`` present at all (even
empty) disables colour, ``GRANULE_FORCE_COLOR`` present forces it, and otherwise a
stream is coloured only when it is a tty.

>>> paint("hi", fg="red", bold=True) == "hi" or "\\x1b[" in paint("hi", fg="red", bold=True)
True
>>> visible_width("東京")
4
>>> human_bytes(1536)
'1.5 KiB'
"""

from __future__ import annotations

import math
import os
import re
import sys
import unicodedata
from typing import Sequence

__all__ = [
    "ANSI_PATTERN",
    "NAMED_COLORS",
    "PALETTE",
    "color_ramp",
    "fmt_value",
    "human_bytes",
    "human_duration",
    "human_si",
    "paint",
    "ramp_color",
    "strip_ansi",
    "supports_color",
    "visible_width",
]

#: Matches one ANSI escape sequence (CSI or OSC), so width maths can ignore it.
ANSI_PATTERN = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL or ST
)
_ANSI_RE = ANSI_PATTERN

_RESET = "\x1b[0m"
_SGR = {
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "italic": "\x1b[3m",
    "underline": "\x1b[4m",
}

#: Named colours mapped to xterm-256 palette indexes.
NAMED_COLORS: dict[str, int] = {
    "black": 16,
    "red": 203,
    "green": 114,
    "yellow": 221,
    "blue": 111,
    "magenta": 176,
    "cyan": 117,
    "white": 255,
    "grey": 245,
    "gray": 245,
    "orange": 214,
    "purple": 141,
    "pink": 218,
}

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_INDEX_RE = re.compile(r"^\d{1,3}$")


# --------------------------------------------------------------------------- #
# colour capability
# --------------------------------------------------------------------------- #
def _env_flag(name: str) -> bool:
    """Return whether an environment variable is present (value irrelevant)."""
    return name in os.environ


def supports_color(stream: object | None = None) -> bool:
    """Decide whether ANSI colour should be emitted for ``stream``.

    Order of precedence: ``NO_COLOR`` present disables, ``GRANULE_FORCE_COLOR``
    present enables, ``TERM=dumb`` disables, then ``stream.isatty()`` decides.
    ``stream`` defaults to :data:`sys.stdout`.

    >>> supports_color() in (True, False)
    True
    """
    if _env_flag("NO_COLOR"):
        return False
    if _env_flag("GRANULE_FORCE_COLOR"):
        return True
    target = sys.stdout if stream is None else stream
    if target is None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    isatty = getattr(target, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except Exception:  # closed or exotic stream objects
        return False


_ENV_SIGNATURE: tuple[object, ...] | None = None
_ENV_ENABLED = False


def _color_enabled() -> bool:
    """Cached :func:`supports_color` for :data:`sys.stdout` (env-aware)."""
    global _ENV_SIGNATURE, _ENV_ENABLED
    signature = (
        os.environ.get("NO_COLOR"),
        os.environ.get("GRANULE_FORCE_COLOR"),
        os.environ.get("TERM"),
        id(sys.stdout),
    )
    if signature != _ENV_SIGNATURE:
        _ENV_SIGNATURE = signature
        _ENV_ENABLED = supports_color(sys.stdout)
    return _ENV_ENABLED


# --------------------------------------------------------------------------- #
# painting
# --------------------------------------------------------------------------- #
def _xterm_rgb(index: int) -> tuple[int, int, int]:
    """Map an xterm-256 palette index to an 8-bit RGB triple."""
    if 0 <= index < 16:
        basic = (
            (0, 0, 0),
            (128, 0, 0),
            (0, 128, 0),
            (128, 128, 0),
            (0, 0, 128),
            (128, 0, 128),
            (0, 128, 128),
            (192, 192, 192),
            (128, 128, 128),
            (255, 0, 0),
            (0, 255, 0),
            (255, 255, 0),
            (0, 0, 255),
            (255, 0, 255),
            (0, 255, 255),
            (255, 255, 255),
        )
        return basic[index]
    if 16 <= index <= 231:
        index -= 16
        steps = (0, 95, 135, 175, 215, 255)
        return steps[index // 36], steps[(index % 36) // 6], steps[index % 6]
    if 232 <= index <= 255:
        level = 8 + 10 * (index - 232)
        return level, level, level
    raise ValueError("colour index out of range: %r" % (index,))


def _hex_to_rgb(text: str) -> tuple[int, int, int]:
    """Parse ``#rgb`` / ``#rrggbb`` (the ``#`` is optional)."""
    match = _HEX_RE.match(text.strip())
    if match is None:
        raise ValueError("not a hex colour: %r" % (text,))
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(c * 2 for c in digits)
    return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    """Format an RGB triple as lower-case ``#rrggbb``."""
    return "#%02x%02x%02x" % rgb


def _sgr_code(spec: str, *, background: bool) -> str:
    """Turn a colour specification into an SGR sequence."""
    text = str(spec).strip()
    if text.lower() in NAMED_COLORS:
        index = NAMED_COLORS[text.lower()]
        return "\x1b[%d;5;%dm" % (48 if background else 38, index)
    if _INDEX_RE.match(text):
        value = int(text)
        if value > 255:
            raise ValueError("colour index out of range: %r" % (spec,))
        return "\x1b[%d;5;%dm" % (48 if background else 38, value)
    if _HEX_RE.match(text):
        r, g, b = _hex_to_rgb(text)
        return "\x1b[%d;2;%d;%d;%dm" % (48 if background else 38, r, g, b)
    raise ValueError("unknown colour: %r" % (spec,))


def paint(
    text: str,
    *,
    fg: str | None = None,
    bg: str | None = None,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
) -> str:
    """Wrap ``text`` in ANSI attributes, or return it untouched when colour is off.

    Codes are always emitted in the fixed order ``bold, dim, italic, underline,
    fg, bg`` and the sequence is closed with ``\\x1b[0m``, so nesting/concatenation
    never leaks state.  When :func:`supports_color` is False the text is returned
    byte for byte, with zero escape sequences.

    >>> paint("x", fg="#ff0000", underline=True).endswith("x\\x1b[0m") or paint("x") == "x"
    True
    """
    if not text:
        return text
    if not _color_enabled():
        return text
    codes: list[str] = []
    if bold:
        codes.append(_SGR["bold"])
    if dim:
        codes.append(_SGR["dim"])
    if italic:
        codes.append(_SGR["italic"])
    if underline:
        codes.append(_SGR["underline"])
    if fg is not None:
        codes.append(_sgr_code(fg, background=False))
    if bg is not None:
        codes.append(_sgr_code(bg, background=True))
    if not codes:
        return text
    return "".join(codes) + text + _RESET


def strip_ansi(text: str) -> str:
    """Remove every ANSI escape sequence from ``text``.

    >>> strip_ansi("\\x1b[1mbold\\x1b[0m")
    'bold'
    """
    if "\x1b" not in text:
        return text
    return _ANSI_RE.sub("", text)


# --------------------------------------------------------------------------- #
# display width
# --------------------------------------------------------------------------- #
def _char_width(ch: str) -> int:
    """Cells occupied by a single character: 0, 1 or 2."""
    category = unicodedata.category(ch)
    if category in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def visible_width(text: str) -> int:
    """Display width of ``text`` in terminal cells, ignoring ANSI escapes.

    East-Asian wide/fullwidth characters count as two cells, combining marks and
    format characters (``Mn``/``Me``/``Cf``) count as zero.

    >>> visible_width("abc")
    3
    >>> visible_width("\\x1b[31m東京\\x1b[0m")
    4
    """
    total = 0
    index = 0
    length = len(text)
    while index < length:
        match = _ANSI_RE.match(text, index)
        if match is not None:
            index = match.end()
            continue
        ch = text[index]
        total += _char_width(ch)
        index += 1
    return total


def _clip_text(text: str, width: int, *, ellipsis: str = "…") -> str:
    """Cut ``text`` to at most ``width`` display cells, ending in ``ellipsis``.

    ANSI sequences are copied through untouched (and a reset is appended when they
    were present), so a coloured cell stays coloured after truncation.
    """
    if width <= 0:
        return ""
    if visible_width(text) <= width:
        return text
    marker = ellipsis if visible_width(ellipsis) <= width else ""
    budget = width - visible_width(marker)
    kept: list[str] = []
    used = 0
    index = 0
    length = len(text)
    colourful = False
    while index < length:
        match = _ANSI_RE.match(text, index)
        if match is not None:
            kept.append(match.group())
            index = match.end()
            colourful = True
            continue
        ch = text[index]
        cells = _char_width(ch)
        if cells and used + cells > budget:
            break
        kept.append(ch)
        used += cells
        index += 1
    clipped = "".join(kept) + marker
    if colourful:
        clipped += _RESET
    return clipped


# --------------------------------------------------------------------------- #
# human readable numbers
# --------------------------------------------------------------------------- #
def _one_decimal(value: float) -> str:
    """Format with at most one decimal, dropping a trailing ``.0``."""
    text = "%.1f" % (value,)
    if text.endswith(".0"):
        text = text[:-2]
    if text in ("-0", ""):
        text = "0"
    return text


def human_bytes(n: float) -> str:
    """Format a byte count with binary units (``B``, ``KiB`` .. ``TiB``).

    >>> human_bytes(0)
    '0 B'
    >>> human_bytes(1536)
    '1.5 KiB'
    >>> human_bytes(-2048)
    '-2 KiB'
    """
    value = float(n)
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    if value == 0:
        return "0 B"
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    index = 0
    while magnitude >= 1024.0 and index < len(units) - 1:
        magnitude /= 1024.0
        index += 1
    if index == 0:
        text = str(int(magnitude)) if magnitude.is_integer() else _one_decimal(magnitude)
        return "%s%s B" % (sign, text)
    return "%s%s %s" % (sign, _one_decimal(magnitude), units[index])


def human_duration(ns: float) -> str:
    """Format a nanosecond count compactly: ``12ns``, ``250ms``, ``2m30s``, ``3d``.

    >>> human_duration(12)
    '12ns'
    >>> human_duration(250_000_000)
    '250ms'
    >>> human_duration(150_000_000_000)
    '2m30s'
    """
    value = float(ns)
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    if value == 0:
        return "0ns"
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    if magnitude < 1_000.0:
        return sign + _one_decimal(magnitude) + "ns"
    if magnitude < 1_000_000.0:
        return sign + _one_decimal(magnitude / 1_000.0) + "µs"
    if magnitude < 1_000_000_000.0:
        return sign + _one_decimal(magnitude / 1e6) + "ms"
    seconds = magnitude / 1e9
    if seconds < 59.95:
        return sign + _one_decimal(seconds) + "s"
    if seconds < 3599.5:
        whole = int(round(seconds))
        minutes, rest = divmod(whole, 60)
        if rest:
            return "%s%dm%ds" % (sign, minutes, rest)
        return "%s%dm" % (sign, minutes)
    hours = seconds / 3600.0
    if hours < 24.0:
        return sign + _one_decimal(hours) + "h"
    return sign + _one_decimal(seconds / 86400.0) + "d"


_SI_UNITS = ("", "k", "M", "G", "T", "P", "E", "Z", "Y")


def human_si(n: float) -> str:
    """Format with SI prefixes and no space: ``1.2k``, ``3.4M``, ``5.6G``.

    Values below one are delegated to :func:`fmt_value` so tiny magnitudes stay
    readable instead of rounding to ``0``.

    >>> human_si(1200)
    '1.2k'
    >>> human_si(3_400_000)
    '3.4M'
    """
    value = float(n)
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    if magnitude < 1.0:
        return sign + fmt_value(magnitude)
    index = 0
    while magnitude >= 999.95 and index < len(_SI_UNITS) - 1:
        magnitude /= 1000.0
        index += 1
    if index == 0:
        text = str(int(magnitude)) if magnitude.is_integer() else _one_decimal(magnitude)
        return sign + text
    return sign + _one_decimal(magnitude) + _SI_UNITS[index]


def fmt_value(v: float) -> str:
    """Format a sample value: ``nan``, ``+inf``, ``1.234`` or ``1.234e+09``.

    Six significant digits are used inside ``[1e-3, 1e6)`` with trailing zeros
    trimmed; everything else is scientific with a trimmed mantissa.

    >>> fmt_value(0.0)
    '0'
    >>> fmt_value(1.5)
    '1.5'
    >>> fmt_value(float("nan"))
    'nan'
    >>> fmt_value(1.234e9)
    '1.234e+09'
    """
    value = float(v)
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    if value == 0:
        return "0"
    magnitude = abs(value)
    if 1e-3 <= magnitude < 1e6:
        return "%.6g" % (value,)
    mantissa, exponent = ("%.3e" % (value,)).split("e")
    if "." in mantissa:
        mantissa = mantissa.rstrip("0").rstrip(".")
    if mantissa in ("", "-"):
        mantissa += "0"
    return "%se%s" % (mantissa, exponent)


# --------------------------------------------------------------------------- #
# colour ramps
# --------------------------------------------------------------------------- #
_RAMPS: dict[str, tuple[tuple[int, int, int], ...]] = {
    "viridis": (
        (68, 1, 84),
        (65, 68, 135),
        (42, 120, 142),
        (34, 168, 132),
        (122, 209, 81),
        (253, 231, 37),
    ),
    "plasma": (
        (13, 8, 135),
        (126, 3, 168),
        (204, 71, 120),
        (248, 149, 64),
        (240, 249, 33),
    ),
    "cool": (
        (0, 255, 255),
        (0, 212, 255),
        (90, 155, 255),
        (180, 90, 255),
        (255, 0, 255),
    ),
    "heat": (
        (0, 0, 4),
        (74, 12, 31),
        (176, 42, 42),
        (240, 127, 46),
        (255, 209, 102),
        (255, 255, 255),
    ),
}

#: Ready-made distinct colours for series lines, legends and badges.
PALETTE: tuple[str, ...] = tuple(
    _rgb_to_hex(_xterm_rgb(NAMED_COLORS[name]))
    for name in (
        "red",
        "green",
        "yellow",
        "blue",
        "magenta",
        "cyan",
        "orange",
        "purple",
        "pink",
        "grey",
        "white",
    )
)


def ramp_color(t: float, *, scheme: str = "viridis") -> str:
    """Colour for a normalised position ``t`` in ``[0, 1]`` along ``scheme``.

    >>> ramp_color(0.0)
    '#440154'
    >>> ramp_color(1.0, scheme="heat")
    '#ffffff'
    """
    stops = _RAMPS.get(scheme)
    if stops is None:
        raise ValueError(
            "unknown colour ramp %r (choose from %s)" % (scheme, ", ".join(sorted(_RAMPS)))
        )
    position = float(t)
    if math.isnan(position):
        position = 0.5
    position = min(1.0, max(0.0, position))
    scaled = position * (len(stops) - 1)
    lower = int(math.floor(scaled))
    if lower >= len(stops) - 1:
        return _rgb_to_hex(stops[-1])
    fraction = scaled - lower
    start = stops[lower]
    end = stops[lower + 1]
    mixed = tuple(int(round(start[i] + (end[i] - start[i]) * fraction)) for i in range(3))
    return _rgb_to_hex(mixed)  # type: ignore[arg-type]


def color_ramp(values: Sequence[float], *, scheme: str = "viridis") -> list[str]:
    """Map ``values`` onto ``scheme``, returning one ``#rrggbb`` string each.

    Values are normalised over the finite minimum/maximum.  Non-finite entries and
    an all-equal series take the middle stop, so a flat series still gets a colour.

    >>> color_ramp([0.0, 1.0], scheme="heat")
    ['#000004', '#ffffff']
    >>> color_ramp([5.0, 5.0])
    ['#269089', '#269089']
    """
    if scheme not in _RAMPS:
        raise ValueError(
            "unknown colour ramp %r (choose from %s)" % (scheme, ", ".join(sorted(_RAMPS)))
        )
    numeric = [float(v) for v in values]
    finite = [v for v in numeric if math.isfinite(v)]
    if not finite:
        mid = ramp_color(0.5, scheme=scheme)
        return [mid] * len(numeric)
    low = min(finite)
    high = max(finite)
    out: list[str] = []
    for value in numeric:
        if not math.isfinite(value):
            out.append(ramp_color(0.5, scheme=scheme))
            continue
        if high <= low:
            out.append(ramp_color(0.5, scheme=scheme))
            continue
        out.append(ramp_color((value - low) / (high - low), scheme=scheme))
    return out
