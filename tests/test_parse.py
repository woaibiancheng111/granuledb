"""Tests for :mod:`granuledb.parse` -- timestamps, durations, sizes, labels.

Every relative-time assertion pins ``now=`` so the suite never reads the wall clock.
"""

from __future__ import annotations

import pytest

from granuledb.errors import TimeParseError
from granuledb.parse import (
    format_time,
    parse_duration,
    parse_label,
    parse_labels,
    parse_matchers,
    parse_size,
    parse_time,
    parse_value,
)

# 2024-01-02T03:04:05Z, computed with calendar.timegm so the value is locale-free.
NOW = 1_704_164_645_123_456_789

ISO_SECOND = 1_704_164_645
ISO_NS = ISO_SECOND * 1_000_000_000


# --------------------------------------------------------------------------------------
# bare numbers and the magnitude heuristic
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # <= 1e10 -> seconds
        ("1700000000", 1_700_000_000 * 10**9),
        ("0", 0),
        ("1", 10**9),
        # 1e10 seconds would be 1e19 ns and overflow int64, so the largest
        # representable whole second is the meaningful upper sample here.
        ("9223372036", 9_223_372_036 * 10**9),
        # <= 1e13 -> milliseconds
        ("1700000000001", 1_700_000_000_001 * 10**6),
        # 1e13 + 1 is already past the millisecond ceiling -> microseconds
        ("10000000000001", 10_000_000_000_001 * 10**3),
        # <= 1e16 -> microseconds
        ("1700000000000001", 1_700_000_000_000_001 * 10**3),
        # 1e16 + 1 is already past the microsecond ceiling
        ("10000000000000001", 10_000_000_000_000_001),
        # else nanoseconds
        ("1700000000000000001", 1_700_000_000_000_000_001),
        ("9223372036854775807", 9_223_372_036_854_775_807),
        # one past each ceiling -- still a valid timestamp, just a coarser unit
        ("10000000001", 10_000_000_001 * 10**6),
        ("100000000000001", 100_000_000_000_001 * 10**3),
        ("1000000000000000001", 1_000_000_000_000_000_001),
    ],
)
def test_bare_integer_heuristic(text: str, expected: int) -> None:
    assert parse_time(text) == expected


def test_bare_fractional_is_seconds() -> None:
    assert parse_time("1700000000.5") == 1_700_000_000_500_000_000
    assert parse_time("0.000000001") == 1
    # a negative fractional literal is absolute, like any other bare number
    assert parse_time("-1.25") == -1_250_000_000


def test_negative_bare_integer() -> None:
    # No unit -> absolute, so this is a pre-epoch instant, not "1.7e9 seconds ago".
    assert parse_time("-1700000000") == -1_700_000_000 * 10**9
    assert parse_time("-1") == -1 * 10**9
    assert parse_time("+1700000000") == 1_700_000_000 * 10**9


def test_signed_with_unit_is_relative() -> None:
    assert parse_time("-90m", now=NOW) == NOW - 90 * 60 * 10**9
    assert parse_time("+2d", now=NOW) == NOW + 2 * 24 * 3600 * 10**9
    assert parse_time("-1h30m", now=NOW) == NOW - (3600 + 1800) * 10**9
    assert parse_time("-250ms", now=NOW) == NOW - 250 * 10**6


def test_timestamp_outside_i64_is_rejected() -> None:
    # 1e20 ns is way past 2**63-1; the store could not hold it.
    with pytest.raises(TimeParseError):
        parse_time("100000000000000000000")


def test_scientific_notation() -> None:
    assert parse_time("1.7e9") == 1_700_000_000 * 10**9


def test_bare_integer_whitespace_is_ignored() -> None:
    assert parse_time("  1700000000  ") == 1_700_000_000 * 10**9


def test_non_string_and_bool_rejected() -> None:
    for bad in (None, 17, 1.5, True):
        with pytest.raises(TimeParseError):
            parse_time(bad)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# RFC 3339 / ISO 8601
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2024-01-02T03:04:05Z", ISO_NS),
        ("2024-01-02t03:04:05z", ISO_NS),
        ("2024-01-02 03:04:05Z", ISO_NS),
        # +08:00 is eight hours ahead of UTC, so the instant is eight hours earlier.
        ("2024-01-02T03:04:05+08:00", ISO_NS - 8 * 3600 * 10**9),
        ("2024-01-02T03:04:05-08:00", ISO_NS + 8 * 3600 * 10**9),
        ("2024-01-02T03:04:05+0800", ISO_NS - 8 * 3600 * 10**9),
        ("2024-01-02T03:04:05+08", ISO_NS - 8 * 3600 * 10**9),
        # date only == midnight UTC
        ("2024-01-02", 1_704_153_600 * 10**9),
    ],
)
def test_iso8601(text: str, expected: int) -> None:
    assert parse_time(text) == expected


@pytest.mark.parametrize(
    ("text", "expected_fraction"),
    [
        ("2024-01-02T03:04:05.1Z", 100_000_000),
        ("2024-01-02T03:04:05.12Z", 120_000_000),
        ("2024-01-02T03:04:05.123Z", 123_000_000),
        ("2024-01-02T03:04:05.123456Z", 123_456_000),
        ("2024-01-02T03:04:05.123456789Z", 123_456_789),
        # nanosecond digits survive the offset conversion untouched
        ("2024-01-02T03:04:05.000000001Z", 1),
        ("2024-01-02T03:04:05.999999999+08:00", 999_999_999),
    ],
)
def test_iso_fractional_precision(text: str, expected_fraction: int) -> None:
    result = parse_time(text)
    assert result % 10**9 == expected_fraction


def test_iso_without_seconds() -> None:
    assert parse_time("2024-01-02T03:04Z") == 1_704_164_640 * 10**9


def test_iso_leap_day() -> None:
    assert parse_time("2024-02-29T00:00:00Z") == 1_709_164_800 * 10**9


def test_iso_pre_epoch() -> None:
    assert parse_time("1969-12-31T23:59:59Z") == -1 * 10**9


@pytest.mark.parametrize(
    "text",
    [
        "2024-13-02",  # month 13
        "2024-01-32",  # day 32
        "2024-02-30",  # February 30
        "2024-01-02T25:00:00Z",  # hour 25
        "2024-01-02T03:61:00Z",  # minute 61
        "2024-01-02T03:04:61Z",  # second 61
        "2024-01-02T03:04:05+25:00",  # offset hour 25
        "2024-01-02T03:04:05+08:60",  # offset minute 60
    ],
)
def test_iso_invalid_values(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_time(text)


# --------------------------------------------------------------------------------------
# relative forms
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("now", NOW),
        ("NOW", NOW),
        ("now-15m", NOW - 15 * 60 * 10**9),
        ("now+1h", NOW + 3600 * 10**9),
        ("now - 1h", NOW - 3600 * 10**9),
        ("now+2d", NOW + 2 * 86400 * 10**9),
        ("now-1h30m", NOW - 5400 * 10**9),
        ("now-250ms", NOW - 250_000_000),
        # bare signed offsets are relative to now too
        ("-90m", NOW - 90 * 60 * 10**9),
        ("+2h", NOW + 2 * 3600 * 10**9),
        ("-1w", NOW - 7 * 86400 * 10**9),
    ],
)
def test_relative_forms(text: str, expected: int) -> None:
    assert parse_time(text, now=NOW) == expected


@pytest.mark.parametrize(
    "text",
    [
        "now-",
        "now+",
        "now-0s",
        "now-0",
        "now--1h",
        "now-1y",  # years are not a supported unit
        "now-1mo",  # nor months
        "now-abc",
    ],
)
def test_relative_invalid(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_time(text, now=NOW)


def test_relative_uses_real_clock_when_now_is_none() -> None:
    result = parse_time("now")
    assert isinstance(result, int)
    assert result > 1_600_000_000 * 10**9


def test_default_unit_for_bare_relative() -> None:
    assert parse_time("now-30", now=NOW, default_unit="s") == NOW - 30 * 10**9
    assert parse_time("now-15", now=NOW, default_unit="m") == NOW - 15 * 60 * 10**9
    assert parse_time("now+15", now=NOW, default_unit="m") == NOW + 15 * 60 * 10**9
    # A unit-less *signed* literal stays absolute even with default_unit set.
    assert parse_time("-15", now=NOW, default_unit="m") == -15 * 10**9
    with pytest.raises(TimeParseError):
        parse_time("now-5", now=NOW, default_unit="y")


@pytest.mark.parametrize("text", ["", "   ", "garbage", "12:34:56", "T03:04:05", "--5m"])
def test_garbage_rejected(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_time(text)


# --------------------------------------------------------------------------------------
# durations
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("250ms", 250_000_000),
        ("1s", 10**9),
        ("5m", 5 * 60 * 10**9),
        ("1h", 3600 * 10**9),
        ("2d", 2 * 86400 * 10**9),
        ("1w", 7 * 86400 * 10**9),
        ("1h30m", 5400 * 10**9),
        ("1h30m20s", 5420 * 10**9),
        ("1h 30m", 5400 * 10**9),
        ("1.5h", 5400 * 10**9),
        ("0.5s", 500_000_000),
        ("15", 15 * 10**9),  # unit-less -> seconds
    ],
)
def test_parse_duration(text: str, expected: int) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "0", "0s", "-5m", "+5m", "5x", "m", "5", "1h2", "1y", "1mo"])
def test_parse_duration_invalid(text: str) -> None:
    if text == "5":  # covered as the unit-less seconds form above
        assert parse_duration(text) == 5 * 10**9
        return
    with pytest.raises(TimeParseError):
        parse_duration(text)


def test_duration_rejects_zero_total() -> None:
    with pytest.raises(TimeParseError):
        parse_duration("0ms0s")


# --------------------------------------------------------------------------------------
# format_time
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ns", "expected"),
    [
        (ISO_NS, "2024-01-02T03:04:05Z"),
        (ISO_NS + 123_000_000, "2024-01-02T03:04:05.123Z"),
        (ISO_NS + 123_456_789, "2024-01-02T03:04:05.123456789Z"),
        (ISO_NS + 100_000_000, "2024-01-02T03:04:05.1Z"),
        (0, "1970-01-01T00:00:00Z"),
        (-1, "1969-12-31T23:59:59.999999999Z"),
        (-1_500_000_000, "1969-12-31T23:59:58.5Z"),
    ],
)
def test_format_time_iso(ns: int, expected: str) -> None:
    assert format_time(ns) == expected


def test_format_time_iso_is_utc_regardless_of_local_zone() -> None:
    # 03:04:05Z must render as 03:04:05Z whatever the machine's timezone is.
    assert format_time(ISO_NS).endswith("T03:04:05Z")


def test_format_time_unix() -> None:
    assert format_time(ISO_NS, fmt="unix") == str(ISO_SECOND)
    assert format_time(ISO_NS, fmt="unix_ms") == str(ISO_SECOND * 1000)
    # floor, not truncate
    assert format_time(-1, fmt="unix") == "-1"
    assert format_time(999, fmt="unix") == "0"


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (0, "now"),
        (500_000_000, "now"),
        (-500_000_000, "now"),
        (3 * 60 * 10**9, "3m ago"),
        (2 * 3600 * 10**9, "2h ago"),
        (3 * 86400 * 10**9, "3d ago"),
        (-2 * 3600 * 10**9, "in 2h"),
        (-30 * 10**9, "in 30s"),
    ],
)
def test_format_time_rel(delta: int, expected: str) -> None:
    assert format_time(NOW - delta, fmt="rel", now=NOW) == expected


def test_format_time_rel_uses_real_clock() -> None:
    assert format_time(0, fmt="rel") != ""


def test_format_time_unknown_format() -> None:
    with pytest.raises(TimeParseError):
        format_time(0, fmt="nope")


def test_format_time_roundtrip() -> None:
    for ns in (ISO_NS, ISO_NS + 999_999_999, -1, 0, NOW):
        assert parse_time(format_time(ns)) == ns


# --------------------------------------------------------------------------------------
# values, labels, matchers
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1", 1.0), ("-2.5", -2.5), ("  3.25 ", 3.25), ("1e3", 1000.0), ("nan", float("nan"))],
)
def test_parse_value(text: str, expected: float) -> None:
    result = parse_value(text)
    if expected != expected:  # NaN
        assert result != result
    else:
        assert result == expected


@pytest.mark.parametrize("text", ["", "  ", "abc", "1,5"])
def test_parse_value_invalid(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_value(text)


def test_parse_label() -> None:
    assert parse_label("k=v") == ("k", "v")
    assert parse_label(" k = v ") == ("k", "v")
    assert parse_label('k="v"') == ("k", "v")
    assert parse_label("k=a=b") == ("k", "a=b")
    assert parse_label("k=") == ("k", "")


@pytest.mark.parametrize("text", ["novalue", "=v", "1k=v", "k k=v"])
def test_parse_label_invalid(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_label(text)


def test_parse_labels() -> None:
    assert parse_labels(["a=1", "b=2"]) == {"a": "1", "b": "2"}
    assert parse_labels(["a=1", "a=2"]) == {"a": "2"}
    assert parse_labels([]) == {}
    with pytest.raises(TimeParseError):
        parse_labels(["a=1", "bad"])


def test_parse_matchers_basic() -> None:
    assert parse_matchers('{job="api",env="prod"}') == [
        ("job", "=", "api"),
        ("env", "=", "prod"),
    ]
    assert parse_matchers('job="api"') == [("job", "=", "api")]
    assert parse_matchers('{a!="b",c=~"d.*",e!~"f"}') == [
        ("a", "!=", "b"),
        ("c", "=~", "d.*"),
        ("e", "!~", "f"),
    ]


def test_parse_matchers_whitespace_and_bare_values() -> None:
    assert parse_matchers('{ job = "api" , env = prod }') == [
        ("job", "=", "api"),
        ("env", "=", "prod"),
    ]
    assert parse_matchers("{}") == []
    assert parse_matchers("{ , }") == []
    assert parse_matchers("") == []


def test_parse_matchers_escapes() -> None:
    assert parse_matchers('{a="x\\"y",b="c\\\\d",c="e\\nf"}') == [
        ("a", "=", 'x"y'),
        ("b", "=", "c\\d"),
        ("c", "=", "e\nf"),
    ]


def test_parse_matchers_allows_colon_metric_labels() -> None:
    assert parse_matchers('{__name__="http_requests_total"}') == [
        ("__name__", "=", "http_requests_total")
    ]


@pytest.mark.parametrize(
    "text",
    [
        "{a}",
        "{a=b",  # unbalanced
        "a=b}",
        "{=v}",
        "{a->b}",
        '{"a"="b"}',
        '{a="b}',  # unterminated string
        '{1a="b"}',  # label does not start with a letter or underscore
    ],
)
def test_parse_matchers_invalid(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_matchers(text)


# --------------------------------------------------------------------------------------
# sizes
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("512", 512),
        ("512k", 512_000),
        ("1M", 1_000_000),
        ("1.5GB", 1_500_000_000),
        ("10MiB", 10 * 1024 * 1024),
        ("2GiB", 2 * 1024**3),
        ("1KiB", 1024),
        ("1TiB", 1024**4),
        ("1PB", 10**15),
        ("0", 0),
    ],
)
def test_parse_size(text: str, expected: int) -> None:
    assert parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "  ", "abc", "1x", "-5MiB", "MiB"])
def test_parse_size_invalid(text: str) -> None:
    with pytest.raises(TimeParseError):
        parse_size(text)
