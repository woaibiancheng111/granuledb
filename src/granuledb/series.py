"""Series naming: canonical identity strings, parsing, validation, escaping.

The canonical identity of a series is one string::

    metric{k1="v1",k2="v2"}

Keys are sorted by code point, there are no spaces and no trailing comma, and a
metric without labels is just ``metric``.  Because the identity is a string, the
file format can carry it verbatim and ``Store.series()`` can hand it back
unchanged.

Label values are escaped with a backslash for ``\\``, ``"`` and a real newline
(or a ``\\n`` escape sequence) so the name stays a single line of text and the
format is reversible.
"""

from __future__ import annotations

import re
from typing import Dict, List, Mapping, Optional, Tuple

from .errors import SchemaError

__all__ = [
    "MAX_LABEL_VALUE_LEN",
    "MAX_SERIES_NAME",
    "format_series_name",
    "is_valid_series_name",
    "parse_series_name",
    "quote_label_value",
    "split_metric_and_labels",
    "validate_labels",
    "validate_metric_name",
]

#: Longest canonical series name accepted (matches ``format.MAX_NAME_LEN``).
MAX_SERIES_NAME: int = 4096

#: Longest label value accepted, in characters.
MAX_LABEL_VALUE_LEN: int = 2048

_METRIC_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*\Z")
_LABEL_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")

_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n"}
_UNESCAPES = {"\\": "\\", '"': '"', "n": "\n"}


def validate_metric_name(metric: str) -> str:
    """Return ``metric`` unchanged, or raise :class:`SchemaError`.

    Metric names match ``[a-zA-Z_:][a-zA-Z0-9_:]*``.
    """
    if not isinstance(metric, str):
        raise SchemaError("metric name must be a str, got %r" % type(metric).__name__)
    if not metric:
        raise SchemaError("metric name must not be empty")
    if len(metric) > MAX_SERIES_NAME:
        raise SchemaError(
            "metric name of %d characters exceeds the %d limit" % (len(metric), MAX_SERIES_NAME)
        )
    if not _METRIC_RE.match(metric):
        raise SchemaError("invalid metric name %r: must match [a-zA-Z_:][a-zA-Z0-9_:]*" % metric)
    return metric


def validate_labels(labels: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """Validate and copy a label mapping.

    Returns a new dict with the same entries.  Raises :class:`SchemaError` when a
    key is not a valid label name, a value is not a string, a value is too long,
    or the reserved key ``__name__`` is present.

    ``None`` is accepted and treated as "no labels": the public helpers take
    ``labels=None`` as their default, so the guard has to be reachable at runtime
    even though a plain ``Mapping`` annotation would forbid it.
    """
    if labels is None:
        return {}
    if not isinstance(labels, Mapping):
        raise SchemaError("labels must be a mapping, got %r" % type(labels).__name__)
    result: Dict[str, str] = {}
    for key, value in labels.items():
        if not isinstance(key, str):
            raise SchemaError("label name must be a str, got %r" % (key,))
        if key == "__name__":
            raise SchemaError("label name '__name__' is reserved")
        if not _LABEL_RE.match(key):
            raise SchemaError("invalid label name %r: must match [a-zA-Z_][a-zA-Z0-9_]*" % (key,))
        if not isinstance(value, str):
            raise SchemaError("label %r has a non-str value %r" % (key, value))
        if len(value) > MAX_LABEL_VALUE_LEN:
            raise SchemaError(
                "label %r value of %d characters exceeds the %d limit"
                % (key, len(value), MAX_LABEL_VALUE_LEN)
            )
        result[key] = value
    return result


def quote_label_value(value: str) -> str:
    """Escape a label value for embedding in a canonical series name."""
    if not isinstance(value, str):
        raise SchemaError("label value must be a str, got %r" % (value,))
    return "".join(_ESCAPES.get(char, char) for char in value)


def format_series_name(metric: str, labels: Optional[Mapping[str, str]] = None) -> str:
    """Build the canonical identity string for ``metric`` + ``labels``.

    Keys are sorted, values are escaped, and an empty label set yields the bare
    metric name.  Raises :class:`SchemaError` on invalid input.
    """
    validate_metric_name(metric)
    validated = validate_labels(labels or {})
    if not validated:
        return metric
    parts = []
    for key in sorted(validated):
        parts.append('%s="%s"' % (key, quote_label_value(validated[key])))
    name = "%s{%s}" % (metric, ",".join(parts))
    if len(name) > MAX_SERIES_NAME:
        raise SchemaError(
            "series name of %d characters exceeds the %d limit" % (len(name), MAX_SERIES_NAME)
        )
    return name


def split_metric_and_labels(name: str) -> Tuple[str, Optional[str]]:
    """Split ``name`` into ``(metric, label_body)`` without validating.

    ``label_body`` is ``None`` when the name carries no braces, otherwise the
    raw text between the outermost braces.  Raises :class:`SchemaError` when the
    braces are unbalanced or the name is unreasonably long.
    """
    if not isinstance(name, str):
        raise SchemaError("series name must be a str, got %r" % type(name).__name__)
    if len(name) > MAX_SERIES_NAME:
        raise SchemaError(
            "series name of %d characters exceeds the %d limit" % (len(name), MAX_SERIES_NAME)
        )
    brace = name.find("{")
    if brace < 0:
        return name, None
    if not name.endswith("}"):
        raise SchemaError("series name %r has an opening brace but no closing brace" % name)
    return name[:brace], name[brace + 1 : -1]


def parse_series_name(name: str) -> Tuple[str, Dict[str, str]]:
    """Parse a canonical series name into ``(metric, labels)``.

    The parser is strict about structure but tolerant about key order: it
    accepts any key order and any whitespace between tokens, and it applies the
    same escaping rules :func:`format_series_name` produces.  Raises
    :class:`SchemaError` for anything that is not a well-formed series name.
    """
    metric, body = split_metric_and_labels(name)
    validate_metric_name(metric)
    if body is None:
        return metric, {}
    labels: Dict[str, str] = {}
    if not body.strip():
        return metric, labels
    for entry in _split_entries(body, name):
        key, value = _parse_entry(entry, name)
        if key in labels:
            raise SchemaError("series name %r repeats label %r" % (name, key))
        labels[key] = value
    validate_labels(labels)
    return metric, labels


def _split_entries(body: str, name: str) -> List[str]:
    """Split a label body on top-level commas (commas inside quotes ignored)."""
    entries: List[str] = []
    current: List[str] = []
    in_quotes = False
    escaped = False
    for char in body:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if in_quotes and char == "\\":
            current.append(char)
            escaped = True
            continue
        if char == '"':
            in_quotes = not in_quotes
            current.append(char)
            continue
        if char == "," and not in_quotes:
            entries.append("".join(current))
            current = []
            continue
        current.append(char)
    if in_quotes:
        raise SchemaError("series name %r has an unterminated label value" % name)
    entries.append("".join(current))
    if any(not entry.strip() for entry in entries):
        raise SchemaError("series name %r has an empty label entry" % name)
    return entries


def _parse_entry(entry: str, name: str) -> Tuple[str, str]:
    """Parse one ``key="value"`` entry."""
    text = entry.strip()
    eq = text.find("=")
    if eq < 0:
        raise SchemaError("series name %r has a label without '=': %r" % (name, text))
    key = text[:eq].strip()
    raw_value = text[eq + 1 :].strip()
    if not _LABEL_RE.match(key):
        raise SchemaError("series name %r has an invalid label name %r" % (name, key))
    if len(raw_value) < 2 or raw_value[0] != '"' or raw_value[-1] != '"':
        raise SchemaError("series name %r has an unquoted value for label %r" % (name, key))
    return key, _unescape(raw_value[1:-1], name, key)


def _unescape(text: str, name: str, key: str) -> str:
    """Reverse :func:`quote_label_value` for one label value."""
    out = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 >= length:
            raise SchemaError("series name %r has a dangling escape in label %r" % (name, key))
        escaped = text[index + 1]
        if escaped not in _UNESCAPES:
            raise SchemaError(
                "series name %r has an unknown escape '\\%s' in label %r" % (name, escaped, key)
            )
        out.append(_UNESCAPES[escaped])
        index += 2
    return "".join(out)


def is_valid_series_name(name: str) -> bool:
    """Return True when ``name`` parses as a canonical series name."""
    try:
        parse_series_name(name)
    except SchemaError:
        return False
    return True
