"""Parsing helpers for the ``granule`` command line.

Timestamps are signed 64-bit nanoseconds since the Unix epoch (UTC); values are floats.
Every parser here raises :class:`granuledb.errors.TimeParseError` for input it cannot
understand -- none of them silently falls back to zero.  Nothing in this module touches
the network, the locale, or the current directory, and ``now`` is injectable everywhere it
matters so tests stay deterministic.

Accepted timestamp spellings
----------------------------
============== ===============================================================
``1700000000`` bare number, magnitude heuristic (s / ms / us / ns)
``1700000000.5`` bare fractional number -- always **seconds**
``2024-01-02T03:04:05Z`` RFC 3339 / ISO 8601, ``Z`` or ``+hh:mm`` offset
``2024-01-02 03:04:05.123456789`` space separator, nanosecond fraction
``2024-01-02`` date only -- midnight UTC
``now``, ``now-15m``, ``now+1h`` relative to ``now`` (injectable)
``-90m``, ``+2d`` relative to ``now``
============== ===============================================================
"""

from __future__ import annotations

import calendar
import datetime as _dt
import re
import time
from typing import Sequence

from .errors import TimeParseError

__all__ = [
    "NS_PER_SECOND",
    "format_time",
    "parse_duration",
    "parse_label",
    "parse_labels",
    "parse_matchers",
    "parse_size",
    "parse_time",
    "parse_value",
]

NS_PER_SECOND = 1_000_000_000

_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)

# A plain decimal number, optionally signed ("42", "-3.5", ".25", "5.").
_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
# Scientific notation, only accepted for bare timestamp literals.
_SCI_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")

_ISO_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"(?:[Tt ](?P<hour>\d{2}):(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2})(?:\.(?P<frac>\d{1,9}))?)?"
    r"(?P<tz>[Zz]|[+-]\d{2}(?::?\d{2})?)?)?$"
)

_REL_NOW_RE = re.compile(r"^now\s*([+-])\s*(.+)$", re.IGNORECASE)
_SIGNED_RE = re.compile(r"^([+-])\s*(.+)$")

_DUR_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w)")

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$")

#: nanoseconds per named unit accepted as ``parse_time(default_unit=...)``.
_TIME_UNITS = {
    "ns": 1,
    "us": 1_000,
    "ms": 1_000_000,
    "s": NS_PER_SECOND,
    "m": 60 * NS_PER_SECOND,
    "h": 60 * 60 * NS_PER_SECOND,
    "d": 24 * 60 * 60 * NS_PER_SECOND,
    "w": 7 * 24 * 60 * 60 * NS_PER_SECOND,
}

#: any explicit unit suffix a relative literal may carry (duration or sub-second).
_TIME_UNIT_RE = re.compile(r"(?:ns|us|ms|s|m|h|d|w)$")

#: nanoseconds per duration unit accepted by :func:`parse_duration`.
_DUR_NS = {
    "ms": 1_000_000,
    "s": NS_PER_SECOND,
    "m": 60 * NS_PER_SECOND,
    "h": 60 * 60 * NS_PER_SECOND,
    "d": 24 * 60 * 60 * NS_PER_SECOND,
    "w": 7 * 24 * 60 * 60 * NS_PER_SECOND,
}

#: magnitude thresholds for bare integers (see :func:`parse_time`).
_S_MAX = 10**10
_MS_MAX = 10**13
_US_MAX = 10**16

#: the timestamp domain -- signed 64-bit nanoseconds since the epoch.
_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1

_LABEL_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

_SIZE_POWERS = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4, "p": 5, "e": 6}


# --------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------


def _decimal_ns(text: str, ns_per_unit: int) -> int:
    """Convert an unsigned decimal literal into integer nanoseconds.

    ``ns_per_unit`` is the number of nanoseconds in one unit, so ``text="1.5"`` with
    ``ns_per_unit=1_000`` means 1.5 microseconds -> 1500 ns.  Fractional digits beyond the
    resolution of the unit are truncated rather than rounded (a timestamp is a point on a
    grid, not an estimate).
    """
    if "." in text:
        whole, _, frac = text.partition(".")
    else:
        whole, frac = text, ""
    whole = whole or "0"
    ns = int(whole) * ns_per_unit
    if frac:
        # How many decimal digits of the unit can we honour?
        scale_digits = len(str(ns_per_unit)) - 1
        digits = frac[:scale_digits]
        if digits:
            ns += int(digits) * (ns_per_unit // (10 ** len(digits)))
    return ns


def _scale_for(magnitude: int) -> int:
    """Nanoseconds per unit implied by the magnitude of a bare integer timestamp."""
    if magnitude <= _S_MAX:
        return NS_PER_SECOND
    if magnitude <= _MS_MAX:
        return 1_000_000
    if magnitude <= _US_MAX:
        return 1_000
    return 1


def _checked(ns: int, text: object) -> int:
    """Reject a timestamp the on-disk format cannot hold (outside signed 64-bit ns)."""
    if ns < _I64_MIN or ns > _I64_MAX:
        raise TimeParseError(f"timestamp {text!r} is outside the 64-bit nanosecond range")
    return ns


def _now_ns(now: int | None) -> int:
    return int(now) if now is not None else time.time_ns()


def _string_of(text: object) -> str:
    if isinstance(text, bool) or not isinstance(text, str):
        raise TimeParseError(f"expected a string, got {type(text).__name__}")
    return text


# --------------------------------------------------------------------------------------
# time
# --------------------------------------------------------------------------------------


def _parse_iso(raw: str) -> int | None:
    """Parse an RFC 3339 / ISO 8601 literal, or return ``None`` if it is not one."""
    match = _ISO_RE.match(raw)
    if match is None:
        return None
    year = int(match.group("year"))
    month = int(match.group("month"))
    day = int(match.group("day"))
    hour = int(match.group("hour") or 0)
    minute = int(match.group("minute") or 0)
    second = int(match.group("second") or 0)
    frac = match.group("frac") or ""
    tz = match.group("tz")
    try:
        naive = _dt.datetime(year, month, day, hour, minute, second)
    except ValueError as exc:
        raise TimeParseError(f"invalid date/time {raw!r}: {exc}") from None
    offset = _utc_offset_seconds(tz, raw)
    seconds = calendar.timegm(naive.timetuple()) - offset
    ns = int(frac.ljust(9, "0")) if frac else 0
    return seconds * NS_PER_SECOND + ns


def _utc_offset_seconds(tz: str | None, raw: str) -> int:
    """Seconds east of UTC for a ``Z``/``+hh:mm``/``+hhmm``/``+hh`` suffix."""
    if not tz or tz in ("Z", "z"):
        return 0
    sign = -1 if tz[0] == "-" else 1
    body = tz[1:].replace(":", "")
    if len(body) == 2:
        hours, minutes = int(body), 0
    elif len(body) == 4:
        hours, minutes = int(body[:2]), int(body[2:])
    else:  # pragma: no cover - the regex only admits the shapes above
        raise TimeParseError(f"invalid UTC offset in {raw!r}")
    if hours > 23 or minutes > 59:
        raise TimeParseError(f"invalid UTC offset in {raw!r}")
    return sign * (hours * 3600 + minutes * 60)


def _offset_amount(text: str, default_unit: str) -> int:
    """Parse the amount part of a relative timestamp such as ``now-1h30m``."""
    amount = re.sub(r"\s+", "", text)
    if not amount:
        raise TimeParseError("missing relative offset")
    if amount[0] in "+-":
        raise TimeParseError(f"invalid relative offset {text!r}")
    # A bare amount only reaches here behind an explicit "now", so -- unlike a plain
    # signed literal -- it may be unit-less and fall back to ``default_unit``.
    if _NUM_RE.match(amount):
        unit = (default_unit or "s").lower()
        scale = _TIME_UNITS.get(unit)
        if scale is None:
            raise TimeParseError(f"unknown default unit {default_unit!r}")
        value = _decimal_ns(amount, scale)
        if value <= 0:
            raise TimeParseError(f"relative offset must be positive, got {text!r}")
        return value
    return parse_duration(amount)


def _is_relative_amount(amount: str) -> bool:
    """True when ``amount`` carries a duration unit and so cannot be an absolute time."""
    return _DUR_PART_RE.search(amount) is not None or _TIME_UNIT_RE.search(amount) is not None


def parse_time(text: str, *, now: int | None = None, default_unit: str = "ns") -> int:
    """Parse a timestamp literal into signed nanoseconds since the Unix epoch.

    Bare integers use a magnitude heuristic: ``<= 1e10`` seconds, ``<= 1e13``
    milliseconds, ``<= 1e16`` microseconds, anything larger nanoseconds.  A bare
    fractional literal is always seconds.

    **Relative vs absolute.**  A ``+``/``-`` literal is an offset from *now* only when it
    carries a duration unit (``-90m``, ``+2d``).  A bare signed number has no unit, so it
    is an absolute timestamp like any other (``-1700000000`` is the instant 1.7e9 seconds
    before the epoch).  Relative forms always need ``now``-anchored arithmetic, so
    ``now-30`` is the only shape where a unit-less amount is an offset, and there
    ``default_unit`` names the unit it is measured in.

    Raises :class:`TimeParseError` for anything that is not one of the documented forms.
    """
    raw = _string_of(text).strip()
    if not raw:
        raise TimeParseError("empty timestamp")
    if raw.lower() == "now":
        return _now_ns(now)

    relative = _REL_NOW_RE.match(raw)
    if relative is not None:
        sign, amount = relative.group(1), relative.group(2)
        delta = _offset_amount(amount, default_unit)
        shifted = _now_ns(now) + delta if sign == "+" else _now_ns(now) - delta
        return _checked(shifted, text)

    signed = _SIGNED_RE.match(raw)
    if signed is not None and _is_relative_amount(signed.group(2)):
        sign, amount = signed.group(1), signed.group(2)
        delta = _offset_amount(amount, default_unit)
        shifted = _now_ns(now) + delta if sign == "+" else _now_ns(now) - delta
        return _checked(shifted, text)

    iso = _parse_iso(raw)
    if iso is not None:
        return _checked(iso, text)

    if _NUM_RE.match(raw):
        digits = raw.lstrip("+-")
        negative = raw.startswith("-")
        if "." in digits:
            ns = _decimal_ns(digits, NS_PER_SECOND)
        else:
            magnitude = int(digits)
            ns = magnitude * _scale_for(magnitude)
        return _checked(-ns if negative else ns, text)

    if _SCI_RE.match(raw):
        value = float(raw)
        scaled = int(round(abs(value) * _scale_for(int(abs(value)) or 1)))
        return _checked(-scaled if value < 0 else scaled, text)

    raise TimeParseError(f"cannot parse timestamp {text!r}")


def parse_duration(text: str) -> int:
    """Parse a duration such as ``5m``, ``250ms``, ``1h30m20s`` or ``2w`` into nanoseconds.

    Units are ``ms``, ``s``, ``m``, ``h``, ``d`` and ``w``; a unit-less positive number is
    taken as seconds.  Zero, negative and unknown-unit literals raise ``TimeParseError``.
    """
    raw = re.sub(r"\s+", "", _string_of(text))
    if not raw:
        raise TimeParseError("empty duration")
    total = 0
    position = 0
    seen = False
    for match in _DUR_PART_RE.finditer(raw):
        if match.start() != position:
            raise TimeParseError(f"invalid duration {text!r}")
        amount, unit = match.group(1), match.group(2)
        total += _decimal_ns(amount, _DUR_NS[unit])
        position = match.end()
        seen = True
    if not seen:
        if _NUM_RE.match(raw) and raw[0] not in "+-":
            value = _decimal_ns(raw, NS_PER_SECOND)
            if value <= 0:
                raise TimeParseError(f"duration must be positive, got {text!r}")
            return value
        raise TimeParseError(f"invalid duration {text!r}")
    if position != len(raw):
        raise TimeParseError(f"invalid duration {text!r}")
    if total <= 0:
        raise TimeParseError(f"duration must be positive, got {text!r}")
    return total


def _human_delta(ns: int) -> str:
    """Coarse, locale-free rendering of an absolute elapsed span ("3m", "2h", "1d")."""
    absolute = abs(int(ns))
    if absolute < 60 * NS_PER_SECOND:
        return f"{absolute // NS_PER_SECOND}s"
    if absolute < 3600 * NS_PER_SECOND:
        return f"{absolute // (60 * NS_PER_SECOND)}m"
    if absolute < 48 * 3600 * NS_PER_SECOND:
        return f"{absolute // (3600 * NS_PER_SECOND)}h"
    if absolute < 365 * 24 * 3600 * NS_PER_SECOND:
        return f"{absolute // (24 * 3600 * NS_PER_SECOND)}d"
    return f"{absolute // (365 * 24 * 3600 * NS_PER_SECOND)}y"


def format_time(ns: int, *, fmt: str = "iso", now: int | None = None) -> str:
    """Render a timestamp as ``iso``, ``unix``, ``unix_ms`` or ``rel``.

    ``iso`` is UTC with a nanosecond fraction and trailing zeros trimmed
    (``2024-01-02T03:04:05.123Z``); integer formats return whole seconds/milliseconds
    floored towards minus infinity; ``rel`` is relative to ``now``.
    """
    value = int(ns)
    name = (fmt or "iso").lower()
    if name == "iso":
        seconds, frac = divmod(value, NS_PER_SECOND)
        try:
            moment = _EPOCH + _dt.timedelta(seconds=seconds)
        except (OverflowError, ValueError) as exc:  # pragma: no cover - extreme values
            raise TimeParseError(f"timestamp out of range: {ns}") from exc
        text = (
            f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
            f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
        )
        if frac:
            text += "." + f"{frac:09d}".rstrip("0")
        return text + "Z"
    if name == "unix":
        return str(value // NS_PER_SECOND)
    if name == "unix_ms":
        return str(value // 1_000_000)
    if name == "rel":
        delta = _now_ns(now) - value
        if abs(delta) < NS_PER_SECOND:
            return "now"
        return f"{_human_delta(delta)} ago" if delta > 0 else f"in {_human_delta(delta)}"
    raise TimeParseError(f"unknown time format {fmt!r}")


# --------------------------------------------------------------------------------------
# values, labels, matchers, sizes
# --------------------------------------------------------------------------------------


def parse_value(text: str) -> float:
    """Parse a float literal, rejecting empty input and non-numeric garbage."""
    raw = _string_of(text).strip()
    if not raw:
        raise TimeParseError("empty value")
    try:
        return float(raw)
    except ValueError:
        raise TimeParseError(f"invalid number {text!r}") from None


def parse_label(text: str) -> tuple[str, str]:
    """Split a single ``key=value`` literal; surrounding quotes on the value are dropped."""
    raw = _string_of(text)
    if "=" not in raw:
        raise TimeParseError(f"invalid label {text!r} (expected key=value)")
    key, _, value = raw.partition("=")
    key = key.strip()
    value = value.strip()
    if not key:
        raise TimeParseError(f"invalid label {text!r} (empty key)")
    if not _LABEL_RE.match(key):
        raise TimeParseError(f"invalid label name {key!r}")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return key, value


def parse_labels(items: Sequence[str]) -> dict[str, str]:
    """Parse ``["k=v", ...]`` into a dict; a repeated key keeps its last value."""
    labels: dict[str, str] = {}
    for item in items or ():
        key, value = parse_label(item)
        labels[key] = value
    return labels


def _unquote(value: str) -> str:
    """Expand the escapes accepted inside a quoted matcher value."""
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            out.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}.get(nxt, nxt))
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


_MATCH_OPS = ("!=", "=~", "!~", "=")


def parse_matchers(text: str) -> list[tuple[str, str, str]]:
    """Split a ``{a="b",c!~"d"}`` matcher body into ``(label, op, value)`` triples.

    The braces are optional, whitespace is ignored, and values may be quoted (with
    backslash escapes) or bare up to the next comma.
    """
    body = _string_of(text).strip()
    if body.startswith("{") or body.endswith("}"):
        if not (body.startswith("{") and body.endswith("}")):
            raise TimeParseError(f"unbalanced braces in matcher {text!r}")
        body = body[1:-1]
    result: list[tuple[str, str, str]] = []
    index = 0
    length = len(body)
    while index < length:
        while index < length and (body[index].isspace() or body[index] == ","):
            index += 1
        if index >= length:
            break
        start = index
        while index < length and (body[index].isalnum() or body[index] == "_"):
            index += 1
        label = body[start:index]
        if not label:
            raise TimeParseError(f"invalid matcher {text!r}")
        while index < length and body[index].isspace():
            index += 1
        op = ""
        for candidate in _MATCH_OPS:
            if body.startswith(candidate, index):
                op = candidate
                index += len(candidate)
                break
        if not op:
            raise TimeParseError(f"invalid matcher operator in {text!r}")
        while index < length and body[index].isspace():
            index += 1
        if index < length and body[index] in "\"'":
            quote = body[index]
            index += 1
            chunk: list[str] = []
            closed = False
            while index < length:
                char = body[index]
                if char == "\\" and index + 1 < length:
                    chunk.append(char)
                    chunk.append(body[index + 1])
                    index += 2
                    continue
                if char == quote:
                    index += 1
                    closed = True
                    break
                chunk.append(char)
                index += 1
            if not closed:
                raise TimeParseError(f"unterminated string in matcher {text!r}")
            value = _unquote("".join(chunk))
        else:
            start = index
            while index < length and body[index] != ",":
                index += 1
            value = body[start:index].strip()
        if not _LABEL_RE.match(label):
            raise TimeParseError(f"invalid label name {label!r} in matcher {text!r}")
        result.append((label, op, value))
    return result


def parse_size(text: str) -> int:
    """Parse a byte size: ``512k``/``1.5GB`` decimal, ``10MiB``/``2GiB`` binary."""
    raw = _string_of(text).strip()
    if not raw:
        raise TimeParseError("empty size")
    match = _SIZE_RE.match(raw)
    if match is None:
        raise TimeParseError(f"invalid size {text!r}")
    amount, suffix = match.group(1), match.group(2).lower()
    binary = False
    if suffix.endswith("b"):
        suffix = suffix[:-1]
    if suffix.endswith("i"):
        binary = True
        suffix = suffix[:-1]
    if suffix not in _SIZE_POWERS:
        raise TimeParseError(f"unknown size unit in {text!r}")
    base = 1024 if binary else 1000
    value = float(amount) * (base ** _SIZE_POWERS[suffix])
    if value <= 0:
        return 0
    return int(round(value))
