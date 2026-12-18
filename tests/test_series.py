"""Tests for :mod:`granuledb.series` -- canonical identity strings.

A series name is the database's primary key *and* its on-disk spelling, so the
round trip ``format_series_name -> parse_series_name`` has to be lossless for
every legal metric/label pair, and the formatter has to be canonical: two
callers describing the same series in different orders must produce the same
bytes.
"""

from __future__ import annotations

from typing import Dict

import pytest

from granuledb import series
from granuledb.errors import SchemaError
from granuledb.series import (
    MAX_LABEL_VALUE_LEN,
    MAX_SERIES_NAME,
    format_series_name,
    is_valid_series_name,
    parse_series_name,
    quote_label_value,
    split_metric_and_labels,
    validate_labels,
    validate_metric_name,
)

# --------------------------------------------------------------------------------------
# metric names
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "metric",
    ["cpu", "_private", ":recording", "a", "A", "a1", "a_b", "a:b", "node_load1", "HTTP_REQUESTS"],
)
def test_validate_metric_name_accepts_legal_names(metric: str) -> None:
    """Legal metric names pass through unchanged."""
    assert validate_metric_name(metric) == metric


@pytest.mark.parametrize(
    "metric",
    ["", "1cpu", ".cpu", "cpu-usage", "cpu usage", "cpu{}", "cpu,", "café", "a\nb", " cpu"],
)
def test_validate_metric_name_rejects_illegal_names(metric: str) -> None:
    """Anything outside ``[a-zA-Z_:][a-zA-Z0-9_:]*`` is refused."""
    with pytest.raises(SchemaError):
        validate_metric_name(metric)


@pytest.mark.parametrize("metric", [None, 7, b"cpu", ["cpu"]])
def test_validate_metric_name_rejects_non_strings(metric: object) -> None:
    """A metric name is a str, never a number or bytes."""
    with pytest.raises(SchemaError):
        validate_metric_name(metric)  # type: ignore[arg-type]


def test_validate_metric_name_accepts_the_limit_and_rejects_beyond() -> None:
    """The limit is inclusive at exactly ``MAX_SERIES_NAME`` characters."""
    assert validate_metric_name("a" * MAX_SERIES_NAME) == "a" * MAX_SERIES_NAME
    with pytest.raises(SchemaError):
        validate_metric_name("a" * (MAX_SERIES_NAME + 1))


# --------------------------------------------------------------------------------------
# label validation
# --------------------------------------------------------------------------------------


def test_validate_labels_copies_and_keeps_entries() -> None:
    """Validation returns a new dict with the same content."""
    source = {"host": "web-1", "env": "prod"}
    result = validate_labels(source)
    assert result == source
    assert result is not source


def test_validate_labels_accepts_none_and_empty() -> None:
    """No labels is a legal (and common) case."""
    assert validate_labels(None) == {}  # type: ignore[arg-type]
    assert validate_labels({}) == {}


@pytest.mark.parametrize("labels", [["host"], "host", 42])
def test_validate_labels_rejects_non_mappings(labels: object) -> None:
    """Labels must be a mapping."""
    with pytest.raises(SchemaError):
        validate_labels(labels)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["", "1host", "host-name", "host name", "__name__", "a\nb"])
def test_validate_labels_rejects_bad_keys(key: str) -> None:
    """Label names use the identifier grammar, and ``__name__`` is reserved."""
    with pytest.raises(SchemaError):
        validate_labels({key: "value"})


@pytest.mark.parametrize("value", [1, 1.5, None, b"bytes", ["a"]])
def test_validate_labels_rejects_non_string_values(value: object) -> None:
    """Label values are strings; nothing is coerced."""
    with pytest.raises(SchemaError):
        validate_labels({"host": value})  # type: ignore[dict-item]


def test_validate_labels_enforces_the_value_length_limit() -> None:
    """Values are capped at ``MAX_LABEL_VALUE_LEN`` characters."""
    assert validate_labels({"host": "x" * MAX_LABEL_VALUE_LEN}) == {
        "host": "x" * MAX_LABEL_VALUE_LEN
    }
    with pytest.raises(SchemaError):
        validate_labels({"host": "x" * (MAX_LABEL_VALUE_LEN + 1)})


def test_validate_labels_rejects_non_string_keys() -> None:
    """A non-str key is refused before the regex ever sees it."""
    with pytest.raises(SchemaError):
        validate_labels({1: "value"})  # type: ignore[dict-item]


# --------------------------------------------------------------------------------------
# escaping
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("plain", "plain"),
        ("", ""),
        ("back\\slash", "back\\\\slash"),
        ('say "hi"', 'say \\"hi\\"'),
        ("two\nlines", "two\\nlines"),
        ("\\n literal", "\\\\n literal"),
        ('\\"', '\\\\\\"'),
        ("tab\there", "tab\there"),
        ("unicode ✓ 温度", "unicode ✓ 温度"),
    ],
)
def test_quote_label_value_escapes(raw: str, escaped: str) -> None:
    """Backslash, quote and newline are the only escaped characters."""
    assert quote_label_value(raw) == escaped


def test_quote_label_value_output_never_contains_a_real_newline() -> None:
    """Escaping exists so a name stays one line of text in the file."""
    assert "\n" not in quote_label_value("a\nb\nc")


def test_quote_label_value_round_trips_through_the_parser() -> None:
    """Whatever the escaper emits, the parser reads back verbatim."""
    samples = [
        "plain",
        "",
        '{}",=',
        "back\\slash\\",
        "\\",
        '"',
        '""',
        "line1\nline2",
        "\\n",
        "\\\\",
        'mixed "quotes" and \\backslashes\\ and\nnewlines',
        "温度",
        "  leading and trailing spaces  ",
    ]
    for sample in samples:
        name = format_series_name("m", {"k": sample})
        metric, labels = parse_series_name(name)
        assert metric == "m"
        assert labels == {"k": sample}, "sample %r did not survive: %r" % (sample, name)


def test_quote_label_value_rejects_non_strings() -> None:
    """Values are strings at every layer."""
    with pytest.raises(SchemaError):
        quote_label_value(7)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# formatting
# --------------------------------------------------------------------------------------


def test_format_series_name_without_labels_is_the_metric() -> None:
    """A label-free series is spelled with no braces at all."""
    assert format_series_name("cpu") == "cpu"
    assert format_series_name("cpu", None) == "cpu"
    assert format_series_name("cpu", {}) == "cpu"


def test_format_series_name_is_canonical() -> None:
    """Keys are sorted by code point, separated by commas, with no spaces.

    Sorting is Python's default code-point order, so uppercase keys precede
    lowercase ones -- the point is that the order is a property of the data, not
    of the dict.
    """
    assert format_series_name("cpu", {"host": "web-1", "env": "prod"}) == (
        'cpu{env="prod",host="web-1"}'
    )
    assert format_series_name("cpu", {"b": "2", "a": "1", "C": "3"}) == ('cpu{C="3",a="1",b="2"}')


def test_format_series_name_ignores_insertion_order() -> None:
    """Dict order never leaks into the identity string."""
    first: Dict[str, str] = {"host": "web-1", "env": "prod", "zone": "eu"}
    second: Dict[str, str] = {"zone": "eu", "env": "prod", "host": "web-1"}
    assert format_series_name("cpu", first) == format_series_name("cpu", second)


def test_format_series_name_never_ends_with_a_trailing_comma() -> None:
    """Single-label names make the trailing-comma mistake visible."""
    name = format_series_name("cpu", {"host": "web-1"})
    assert name == 'cpu{host="web-1"}'
    assert ",}" not in name


def test_format_series_name_round_trips_through_the_parser() -> None:
    """The formatter and parser are inverses on a broad sample."""
    cases = [
        ("cpu", {}),
        ("cpu", {"host": "web-1"}),
        ("cpu", {"host": "web-1", "env": "prod"}),
        ("http_requests_total", {"method": "GET", "code": "200"}),
        ("m", {"k": "with, a comma"}),
        ("m", {"k": "with} a brace"}),
        ("m", {"k": "with{ an open brace"}),
        ("m", {"k": 'quote" inside'}),
        ("m", {"k": "new\nline"}),
        ("m", {"k": "back\\slash"}),
        ("temps_celsius", {"city": "北京"}),
        ("a" * 100, {"b" * 50: "c" * 100}),
    ]
    for metric, labels in cases:
        name = format_series_name(metric, labels)
        assert parse_series_name(name) == (metric, labels)


def test_format_series_name_rejects_invalid_input() -> None:
    """Metric and label validation both apply before formatting."""
    with pytest.raises(SchemaError):
        format_series_name("1cpu")
    with pytest.raises(SchemaError):
        format_series_name("cpu", {"bad-key": "v"})
    with pytest.raises(SchemaError):
        format_series_name("cpu", {"host": 1})  # type: ignore[dict-item]


def test_format_series_name_enforces_the_total_length_limit() -> None:
    """The composed name, not just the metric, must fit the limit."""
    metric = "m" * 4000
    labels = {"k": "v" * 1000}
    with pytest.raises(SchemaError):
        format_series_name(metric, labels)


# --------------------------------------------------------------------------------------
# splitting
# --------------------------------------------------------------------------------------


def test_split_metric_and_labels() -> None:
    """Splitting is purely structural: no validation of the parts."""
    assert split_metric_and_labels("cpu") == ("cpu", None)
    assert split_metric_and_labels('cpu{host="a"}') == ("cpu", 'host="a"')
    assert split_metric_and_labels("cpu{}") == ("cpu", "")
    assert split_metric_and_labels('cpu{a="}",b="1"}') == ("cpu", 'a="}",b="1"')


def test_split_metric_and_labels_rejects_unbalanced_braces() -> None:
    """An opening brace without a closing one is a structural error."""
    with pytest.raises(SchemaError):
        split_metric_and_labels('cpu{host="a"')


def test_split_metric_and_labels_rejects_non_strings_and_long_names() -> None:
    """Type and length are checked before any splitting."""
    with pytest.raises(SchemaError):
        split_metric_and_labels(7)  # type: ignore[arg-type]
    with pytest.raises(SchemaError):
        split_metric_and_labels("a" * (MAX_SERIES_NAME + 1))


# --------------------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------------------


def test_parse_series_name_without_labels() -> None:
    """A bare metric parses to itself with an empty label dict."""
    assert parse_series_name("cpu") == ("cpu", {})
    assert parse_series_name("cpu{}") == ("cpu", {})
    assert parse_series_name("cpu{   }") == ("cpu", {})


def test_parse_series_name_is_tolerant_of_spacing_and_order() -> None:
    """Hand-written names parse even when they are not canonical.

    Whitespace is allowed between tokens but not inside the metric itself, so
    the space before the brace is trimmed while ``host = "x"`` is accepted.
    """
    assert parse_series_name('cpu{b="2", a = "1"}') == ("cpu", {"a": "1", "b": "2"})
    assert parse_series_name('cpu{ host="x" }') == ("cpu", {"host": "x"})


def test_parse_series_name_accepts_commas_and_braces_inside_values() -> None:
    """Commas and braces inside a quoted value do not split entries."""
    assert parse_series_name('cpu{a="1,2",b="{x}"}') == ("cpu", {"a": "1,2", "b": "{x}"})


def test_parse_series_name_keeps_spaces_inside_values() -> None:
    """Only the token edges are trimmed; value content is preserved."""
    assert parse_series_name('cpu{k="  padded  "}') == ("cpu", {"k": "  padded  "})


@pytest.mark.parametrize(
    "name",
    [
        'cpu{host="a"',  # no closing brace
        'cpu{host="a",host="b"}',  # duplicate label
        'cpu{host="a",}',  # empty entry
        'cpu{,host="a"}',  # empty entry
        "cpu{host}",  # no '='
        'cpu{="a"}',  # empty key
        'cpu{1host="a"}',  # invalid key
        "cpu{host=a}",  # unquoted value
        'cpu{host="a}',  # unterminated quote
        "cpu{host='a'}",  # single quotes
        'cpu{host="a"b}',  # junk after the closing quote
        'cpu{host="a\\"}',  # dangling escape
        'cpu{host="a\\qb"}',  # unknown escape
        "1cpu",  # invalid metric
        "",
    ],
)
def test_parse_series_name_rejects_malformed_names(name: str) -> None:
    """Every structural mistake is a SchemaError, never a silent guess."""
    with pytest.raises(SchemaError):
        parse_series_name(name)


def test_parse_series_name_rejects_illegal_value_length() -> None:
    """The parsed result goes through the same label validation as the writer."""
    too_long = 'cpu{k="%s"}' % ("v" * (MAX_LABEL_VALUE_LEN + 1))
    with pytest.raises(SchemaError):
        parse_series_name(too_long)


def test_parse_series_name_rejects_non_strings() -> None:
    """The parser expects a str."""
    with pytest.raises(SchemaError):
        parse_series_name(None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# is_valid_series_name
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cpu", True),
        ("cpu{}", True),
        ('cpu{host="a"}', True),
        ('cpu{host="a",env="prod"}', True),
        ('cpu{b="2",a="1"}', True),
        ("", False),
        ("1cpu", False),
        ('cpu{host="a"', False),
        ('cpu{host="a",host="b"}', False),
        ("cpu{host}", False),
        (42, False),
        (None, False),
    ],
)
def test_is_valid_series_name(name: object, expected: bool) -> None:
    """The predicate never raises; it answers False for anything unparseable."""
    assert is_valid_series_name(name) is expected  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# properties shared with the storage layer
# --------------------------------------------------------------------------------------


def test_every_formatted_name_is_valid_and_reparses_identically() -> None:
    """A name the writer stores is always a name the reader can parse."""
    for metric in ("m", "cpu_seconds_total", "_x", ":y"):
        for labels in (None, {}, {"a": "1"}, {"a": "1", "b": "2"}, {"z": '\\"'}):
            name = format_series_name(metric, labels)
            assert is_valid_series_name(name)
            assert format_series_name(*parse_series_name(name)) == name


def test_module_limits_match_the_file_format() -> None:
    """The name limit cannot exceed the SERIES payload's 4096-byte cap."""
    from granuledb import format as fmt

    assert MAX_SERIES_NAME == fmt.MAX_NAME_LEN == 4096
    assert series.MAX_LABEL_VALUE_LEN == 2048
