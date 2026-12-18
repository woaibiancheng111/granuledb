"""Unit tests for :mod:`granuledb.query`.

The store is a hand-written fake that implements exactly the two methods the
query engine is allowed to touch (``series()`` and ``read()``).  Nothing here
imports :mod:`granuledb.storage`, so these tests stand on their own while the
storage engine is developed in parallel.
"""

import json
import math
import re

import pytest

from granuledb.errors import AggregationError, QueryError
from granuledb.query import (
    _PARSE_CACHE,
    DEFAULT_LOOKBACK,
    MAX_GRID_POINTS,
    MIN_STEP_NS,
    PARSE_CACHE_SIZE,
    AggregationExpr,
    FunctionExpr,
    Match,
    NumberExpr,
    Point,
    Query,
    QueryResult,
    SelectorExpr,
    Series,
    VectorSelector,
    clear_parse_cache,
    format_group_name,
    parse_expression,
    parse_series_name,
    quote_label_value,
)

SECOND = 1_000_000_000
MINUTE = 60 * SECOND


# --------------------------------------------------------------------------
# the fake store
# --------------------------------------------------------------------------


class FakeMeta:
    """The three attributes the engine reads off a series metadata object."""

    def __init__(self, name, metric=None, labels=None):
        self.name = name
        if metric is None or labels is None:
            parsed_metric, parsed_labels = parse_series_name(name)
            metric = parsed_metric if metric is None else metric
            labels = parsed_labels if labels is None else labels
        self.metric = metric
        self.labels = labels


class NameOnlyMeta:
    """A metadata object carrying only ``name``; the rest is parsed off it."""

    def __init__(self, name):
        self.name = name


class FakeStore:
    """Minimal duck-typed store: a dict of series name -> [(ts, value)]."""

    def __init__(self, data):
        self.data = {name: list(points) for name, points in data.items()}
        self.reads = []

    def series(self):
        return [FakeMeta(name) for name in self.data]

    def read(self, name, *, start=None, end=None):
        self.reads.append((name, start, end))
        points = self.data.get(name)
        if points is None:
            # A store may hand out metadata whose ``name`` is the canonical
            # ``metric{...}`` form while the raw read is keyed by the metric.
            points = self.data.get(name.split("{")[0], ())
        for ts, value in points:
            if start is not None and ts < start:
                continue
            if end is not None and ts >= end:
                continue
            yield ts, value


def store_with(**series):
    """Build a :class:`FakeStore` from ``name=[(seconds, value), ...]`` kwargs."""
    data = {
        name.replace("__", "{"): [(int(sec * SECOND), float(val)) for sec, val in points]
        for name, points in series.items()
    }
    return FakeStore(data)


COUNTER = 'http_requests_total{job="api",instance="a"}'
COUNTER_WEB = 'http_requests_total{job="web",instance="b"}'


def counter_store():
    """Two counters, one sample per second for 11 seconds (0..10)."""
    return FakeStore(
        {
            COUNTER: [(index * SECOND, float(index)) for index in range(11)],
            COUNTER_WEB: [(index * SECOND, float(index * 2)) for index in range(11)],
        }
    )


# --------------------------------------------------------------------------
# selector parsing: every matcher operator
# --------------------------------------------------------------------------


def test_equal_matcher():
    node = parse_expression('up{job="api"}')
    assert isinstance(node, SelectorExpr)
    assert node.selector.metric == "up"
    assert node.selector.matchers == (Match("job", "=", "api"),)


def test_not_equal_matcher():
    selector = parse_expression('up{job!="api"}').selector
    assert selector.matchers[0].op == "!="
    assert selector.matchers[0].matches({"job": "web"}, "up") is True
    assert selector.matchers[0].matches({"job": "api"}, "up") is False


def test_regex_matchers_anchor_on_the_whole_value():
    selector = parse_expression('up{job=~"api.*"}').selector
    matcher = selector.matchers[0]
    assert matcher.matches({"job": "api"}, "up") is True
    assert matcher.matches({"job": "api-2"}, "up") is True
    # `api` alone must not match `api-2`: the pattern is fully anchored.
    narrow = parse_expression('up{job=~"api"}').selector.matchers[0]
    assert narrow.matches({"job": "api"}, "up") is True
    assert narrow.matches({"job": "api-2"}, "up") is False


def test_negative_regex_matcher():
    matcher = parse_expression('up{job!~"api"}').selector.matchers[0]
    assert matcher.op == "!~"
    assert matcher.matches({"job": "web"}, "up") is True
    assert matcher.matches({"job": "api"}, "up") is False


def test_matchers_see_a_missing_label_as_empty():
    eq = parse_expression('up{env=""}').selector.matchers[0]
    assert eq.matches({}, "up") is True
    ne = parse_expression('up{env!=""}').selector.matchers[0]
    assert ne.matches({}, "up") is False
    rx = parse_expression('up{env=~".*"}').selector.matchers[0]
    assert rx.matches({}, "up") is True


def test_name_matcher_compares_against_the_metric():
    selector = parse_expression('{__name__="up"}').selector
    assert selector.metric is None
    assert selector.matches('up{job="api"}') is True
    assert selector.matches('down{job="api"}') is False


def test_wildcard_only_selector():
    selector = parse_expression('{job="api"}').selector
    assert selector.metric is None
    assert selector.matchers == (Match("job", "=", "api"),)
    assert selector.matches('up{job="api"}') is True
    assert selector.matches('other{job="api"}') is True
    assert selector.matches('up{job="web"}') is False


def test_selector_without_matchers():
    selector = parse_expression("up").selector
    assert selector.metric == "up"
    assert selector.matchers == ()
    assert selector.range_ns is None
    assert selector.has_range is False
    assert selector.matches("up") is True
    assert selector.matches('up{a="1"}') is True


def test_multiple_matchers_are_conjunctive():
    selector = parse_expression('up{job="api",instance=~"a.+"}').selector
    assert len(selector.matchers) == 2
    assert selector.matches('up{job="api",instance="a1"}') is True
    assert selector.matches('up{job="api",instance="b1"}') is False
    assert selector.matches('up{job="web",instance="a1"}') is False


# --------------------------------------------------------------------------
# string literals: quoting and escapes
# --------------------------------------------------------------------------


def test_double_quoted_escapes():
    node = parse_expression(r'up{msg="a\nb\tc\"d\\e"}')
    assert node.selector.matchers[0].value == 'a\nb\tc"d\\e'


def test_single_quoted_literal():
    node = parse_expression("up{job='api'}")
    assert node.selector.matchers[0].value == "api"


def test_raw_backtick_literal_keeps_backslashes():
    node = parse_expression(r"up{path=`C:\temp\x`}")
    assert node.selector.matchers[0].value == r"C:\temp\x"


def test_backtick_raw_regex():
    # A backtick literal is a raw *string*, not a pattern: with ``=`` the value
    # is compared verbatim, so regex metacharacters are inert.
    node = parse_expression("up{job=`api-[0-9]+`}")
    matcher = node.selector.matchers[0]
    assert matcher.op == "="
    assert matcher.value == "api-[0-9]+"
    assert matcher.matches({"job": "api-[0-9]+"}, "up") is True
    assert matcher.matches({"job": "api-7"}, "up") is False


def test_backtick_raw_string_as_a_regex_pattern():
    # ``=~`` on a backtick value still compiles the text as a pattern.
    node = parse_expression("up{job=~`api-[0-9]+`}")
    matcher = node.selector.matchers[0]
    assert matcher.op == "=~"
    assert matcher.matches({"job": "api-7"}, "up") is True
    assert matcher.matches({"job": "api-x"}, "up") is False


def test_unterminated_strings():
    for text in ('up{a="x}', "up{a=`x}", 'up{a="x\\'):
        with pytest.raises(QueryError) as info:
            parse_expression(text)
        assert "at position" in str(info.value)


def test_invalid_escape_sequence():
    with pytest.raises(QueryError) as info:
        parse_expression(r'up{a="x\qy"}')
    assert "invalid escape sequence" in str(info.value)


# --------------------------------------------------------------------------
# durations
# --------------------------------------------------------------------------


def test_single_unit_durations():
    assert parse_expression("up[250ms]").selector.range_ns == 250_000_000
    assert parse_expression("up[30s]").selector.range_ns == 30 * SECOND
    assert parse_expression("up[5m]").selector.range_ns == 5 * MINUTE
    assert parse_expression("up[2h]").selector.range_ns == 2 * 3600 * SECOND
    assert parse_expression("up[1d]").selector.range_ns == 86400 * SECOND
    assert parse_expression("up[1w]").selector.range_ns == 7 * 86400 * SECOND


def test_compound_durations():
    assert parse_expression("up[1h30m]").selector.range_ns == 5400 * SECOND
    assert parse_expression("up[1h30m20s]").selector.range_ns == 5420 * SECOND
    assert parse_expression("up[1h30m20s250ms]").selector.range_ns == (5420 * SECOND + 250_000_000)


def test_fractional_duration():
    assert parse_expression("up[1.5m]").selector.range_ns == 90 * SECOND


def test_bad_duration_is_rejected_with_a_position():
    with pytest.raises(QueryError) as info:
        parse_expression("up[5x]")
    message = str(info.value)
    assert "invalid duration" in message
    assert "at position 3" in message


def test_zero_and_negative_durations_are_rejected():
    with pytest.raises(QueryError):
        parse_expression("up[0s]")
    with pytest.raises(QueryError):
        parse_expression("up[-5m]")


# --------------------------------------------------------------------------
# parse errors
# --------------------------------------------------------------------------


def test_empty_expression():
    with pytest.raises(QueryError) as info:
        parse_expression("")
    assert "empty expression" in str(info.value)
    assert "position 0" in str(info.value)


def test_whitespace_only_expression():
    with pytest.raises(QueryError):
        parse_expression("   \t ")


def test_trailing_comma_in_matchers():
    with pytest.raises(QueryError) as info:
        parse_expression('up{a="1",}')
    message = str(info.value)
    assert "trailing comma" in message
    assert "at position" in message


def test_trailing_comma_in_grouping():
    with pytest.raises(QueryError) as info:
        parse_expression("sum by (job,) (up)")
    assert "trailing comma" in str(info.value)


def test_unknown_function():
    with pytest.raises(QueryError) as info:
        parse_expression("rat(up)")
    message = str(info.value)
    assert "unknown function 'rat'" in message
    assert "position 0" in message


def test_misplaced_by_after_a_function():
    with pytest.raises(QueryError) as info:
        parse_expression("rate(up[5m]) by (job)")
    message = str(info.value)
    assert "unexpected 'by'" in message
    assert "position 13" in message


def test_misplaced_by_after_a_selector():
    with pytest.raises(QueryError) as info:
        parse_expression("up by (job)")
    assert "unexpected 'by'" in str(info.value)


def test_unclosed_selector():
    with pytest.raises(QueryError) as info:
        parse_expression('up{a="1"')
    assert "expected '}'" in str(info.value)


def test_unclosed_grouping():
    with pytest.raises(QueryError) as info:
        parse_expression("sum by (job (up)")
    assert "expected ','" in str(info.value) or "expected ')'" in str(info.value)


def test_empty_matcher_list():
    with pytest.raises(QueryError) as info:
        parse_expression("up{}")
    assert "a label matcher" in str(info.value)


def test_matcher_value_must_be_a_string():
    with pytest.raises(QueryError) as info:
        parse_expression("up{a=1}")
    assert "a quoted string" in str(info.value)


def test_matcher_operator_required():
    with pytest.raises(QueryError) as info:
        parse_expression('up{a "1"}')
    assert "a match operator" in str(info.value)


def test_unknown_label_character():
    with pytest.raises(QueryError):
        parse_expression('up{a-b="1"}')


def test_invalid_regex():
    with pytest.raises(QueryError) as info:
        parse_expression('up{a=~"("}')
    assert "invalid regular expression" in str(info.value)


def test_regex_matcher_compiles_itself_outside_the_parser():
    # ``Match`` is public, so it must anchor and validate on its own.
    matcher = Match("job", "=~", "api.*")
    assert matcher.matches({"job": "api-1"}, "up") is True
    assert matcher.matches({"job": "xapi-1"}, "up") is False
    assert matcher.matches({}, "up") is False
    with pytest.raises(QueryError) as info:
        Match("job", "=~", "(((")
    assert "invalid regular expression" in str(info.value)
    assert info.value.__cause__ is not None


def test_match_rejects_an_unknown_operator():
    with pytest.raises(QueryError) as info:
        Match("job", "~~", "x")
    assert "unknown match operator" in str(info.value)


def test_matcher_dict_form():
    matcher = Match("job", "!=", "api")
    assert matcher.to_dict() == {"label": "job", "op": "!=", "value": "api"}


def test_label_name_must_be_a_name_not_a_quoted_string():
    with pytest.raises(QueryError) as info:
        parse_expression("sum by ('a') (up)")
    assert "a label name" in str(info.value)
    with pytest.raises(QueryError) as info:
        parse_expression("sum by (1) (up)")
    assert "a label name" in str(info.value)


def test_matcher_without_a_label():
    with pytest.raises(QueryError) as info:
        parse_expression('up{=~"x"}')
    assert "a label name" in str(info.value)
    assert "position 3" in str(info.value)


def test_truncated_matcher_and_range():
    with pytest.raises(QueryError) as info:
        parse_expression("up{")
    assert "end of expression" in str(info.value)
    with pytest.raises(QueryError) as info:
        parse_expression("up[5m")
    assert "expected ']'" in str(info.value)
    with pytest.raises(QueryError) as info:
        parse_expression("x[5m")
    assert "expected ']'" in str(info.value)


def test_function_rejects_a_nested_expression_argument():
    with pytest.raises(QueryError) as info:
        parse_expression("abs(sum(up))")
    assert "accepts only a selector or a number" in str(info.value)
    assert "position 4" in str(info.value)


def test_parameter_aggregations_need_their_number():
    with pytest.raises(QueryError) as info:
        parse_expression("quantile(up)")
    assert "requires a second numeric argument" in str(info.value)
    with pytest.raises(QueryError) as info:
        parse_expression("topk(up)")
    assert "requires a second numeric argument" in str(info.value)


def test_parameter_aggregations_reject_a_non_numeric_parameter():
    with pytest.raises(QueryError) as info:
        parse_expression("topk(foo, up)")
    assert "expected a number" in str(info.value)


def test_parameterised_aggregation_needs_a_comma():
    with pytest.raises(QueryError) as info:
        parse_expression("quantile(0.9 up)")
    assert "',' after the numeric argument" in str(info.value)


def test_parameterised_aggregation_closes_after_its_parameter():
    with pytest.raises(QueryError) as info:
        parse_expression("topk(3, up 4)")
    assert "expected ')'" in str(info.value)


def test_quantile_over_time_needs_its_quantile():
    with pytest.raises(QueryError) as info:
        parse_expression("quantile_over_time(up[5m])")
    assert "expected ','" in str(info.value)


def test_cached_parse_error_is_raised_again():
    for _ in range(3):
        with pytest.raises(QueryError):
            parse_expression("rate(up[5m]) by (job)")


def test_absent_function_argument_is_rejected_at_evaluation():
    # ``abs()`` parses (the grammar lets the argument slot be empty) and is
    # rejected by the evaluator, which is where "no argument" is meaningful.
    store = FakeStore({"up": [(0, 1.0)]})
    with pytest.raises(AggregationError) as info:
        Query(store).query("abs()", start=0, end=0)
    assert "needs an argument" in str(info.value)


def test_aggregation_by_the_metric_name_label():
    store = FakeStore({'c{a="1"}': [(0, 1.0)], 'c{a="2"}': [(0, 2.0)]})
    result = Query(store).query("sum by (__name__) (c)", start=0, end=0)
    assert [series.name for series in result.series] == ['{__name__="c"}']
    assert result.series[0].labels == {"__name__": "c"}
    assert result.series[0].points[0].value == pytest.approx(3.0)


def test_grouping_ignores_a_label_the_series_does_not_carry():
    store = FakeStore({'up{a="1"}': [(0, 1.0)]})
    result = Query(store).query("sum by (a, nope) (up)", start=0, end=0)
    assert result.series[0].labels == {"a": "1"}


def test_unknown_aggregation_name_is_an_unknown_function():
    with pytest.raises(QueryError) as info:
        parse_expression("median(up)")
    assert "unknown function 'median'" in str(info.value)


def test_quantile_requires_a_numeric_argument():
    with pytest.raises(QueryError) as info:
        parse_expression("quantile(up)")
    assert "requires a second numeric argument" in str(info.value)


def test_aggregation_rejects_extra_argument():
    with pytest.raises(QueryError) as info:
        parse_expression("sum(up, 2)")
    assert "takes a single argument" in str(info.value)


def test_function_rejects_extra_argument():
    with pytest.raises(QueryError) as info:
        parse_expression("abs(up, 2)")
    assert "takes a single argument" in str(info.value)


def test_trailing_garbage():
    with pytest.raises(QueryError) as info:
        parse_expression("up down")
    assert "expected end of expression" in str(info.value)


def test_non_string_expression():
    with pytest.raises(QueryError):
        parse_expression(42)


# --------------------------------------------------------------------------
# expression shapes
# --------------------------------------------------------------------------


def test_function_expression_shape():
    node = parse_expression("rate(up[5m])")
    assert isinstance(node, FunctionExpr)
    assert node.name == "rate"
    assert node.param is None
    assert isinstance(node.arg, SelectorExpr)
    assert node.arg.selector.range_ns == 5 * MINUTE


def test_quantile_over_time_accepts_both_argument_orders():
    first = parse_expression("quantile_over_time(0.9, up[5m])")
    second = parse_expression("quantile_over_time(up[5m], 0.9)")
    assert first.param == pytest.approx(0.9)
    assert second.param == pytest.approx(0.9)


def test_aggregation_grouping_on_either_side():
    prefix = parse_expression("sum by (job) (up)")
    suffix = parse_expression("sum(up) by (job)")
    assert isinstance(prefix, AggregationExpr)
    assert prefix.grouping == "by"
    assert prefix.labels == ("job",)
    assert suffix.grouping == "by"
    assert suffix.labels == ("job",)


def test_without_grouping():
    node = parse_expression("sum without (instance, job) (up)")
    assert node.grouping == "without"
    assert node.labels == ("instance", "job")


def test_grouping_can_be_empty():
    node = parse_expression("sum by () (up)")
    assert node.grouping == "by"
    assert node.labels == ()


def test_topk_and_quantile_parse_both_orders():
    assert parse_expression("topk(3, up)").param == pytest.approx(3.0)
    assert parse_expression("bottomk(2, up)").param == pytest.approx(2.0)
    assert parse_expression("quantile(0.9, up)").param == pytest.approx(0.9)


def test_number_expression_inside_a_function():
    node = parse_expression("abs(-3.5)")
    assert isinstance(node.arg, NumberExpr)
    assert node.arg.value == pytest.approx(-3.5)


def test_parse_cache_returns_the_same_tree():
    clear_parse_cache()
    first = parse_expression("up")
    second = Query(FakeStore({})).parse("up")
    assert first is second
    assert len(_PARSE_CACHE) == 1
    clear_parse_cache()
    assert not _PARSE_CACHE


def test_parse_cache_is_bounded():
    clear_parse_cache()
    query = Query(FakeStore({}))
    for index in range(PARSE_CACHE_SIZE + 40):
        query.parse("metric_%d" % index)
    assert len(_PARSE_CACHE) == PARSE_CACHE_SIZE
    clear_parse_cache()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def test_parse_series_name():
    assert parse_series_name("up") == ("up", {})
    assert parse_series_name('up{job="api"}') == ("up", {"job": "api"})
    assert parse_series_name('up{a="1",b="2"}') == ("up", {"a": "1", "b": "2"})
    assert parse_series_name('{job="api"}') == ("", {"job": "api"})
    assert parse_series_name('up{msg="say \\"hi\\""}') == ("up", {"msg": 'say "hi"'})


def test_parse_series_name_tolerates_malformed_input():
    # An unclosed label set keeps the labels that were fully read.
    assert parse_series_name('up{a="1"') == ("up", {"a": "1"})
    # A half-written pair stops the scan but keeps the earlier pairs.
    assert parse_series_name('up{a="1",b}') == ("up", {"a": "1"})
    # A non-quoted value is not a label and ends parsing.
    assert parse_series_name("up{a=1}") == ("up", {})


def test_format_group_name():
    assert format_group_name({}) == "{}"
    assert format_group_name({"job": "api"}) == '{job="api"}'
    assert format_group_name({"job": "api", "env": "prod"}) == ('{env="prod", job="api"}')


def test_quote_label_value():
    assert quote_label_value("plain") == "plain"
    assert quote_label_value('a"b') == 'a\\"b'
    assert quote_label_value("a\\b") == "a\\\\b"
    assert quote_label_value("a\nb") == "a\\nb"


# --------------------------------------------------------------------------
# grid construction
# --------------------------------------------------------------------------


def test_grid_is_inclusive_at_the_end():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(11)]})
    result = Query(store).query("http_requests_total", start=0, end=10 * SECOND, step=2 * SECOND)
    assert result.step == 2 * SECOND
    assert [point.ts for point in result.series[0].points] == [
        0,
        2 * SECOND,
        4 * SECOND,
        6 * SECOND,
        8 * SECOND,
        10 * SECOND,
    ]


def test_grid_drops_a_step_that_overshoots_the_end():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(11)]})
    result = Query(store).query(COUNTER.split("{")[0], start=0, end=10 * SECOND, step=3 * SECOND)
    assert [point.ts for point in result.series[0].points] == [
        0,
        3 * SECOND,
        6 * SECOND,
        9 * SECOND,
    ]


def test_grid_aligns_on_start_not_on_epoch():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(11)]})
    result = Query(store).query(
        "http_requests_total", start=SECOND, end=9 * SECOND, step=4 * SECOND
    )
    assert [point.ts for point in result.series[0].points] == [
        SECOND,
        5 * SECOND,
        9 * SECOND,
    ]


def test_end_equal_to_start_yields_one_point():
    store = FakeStore({COUNTER: [(3 * SECOND, 7.0)]})
    result = Query(store).query(
        "http_requests_total", start=3 * SECOND, end=3 * SECOND, step=10 * SECOND
    )
    assert result.step == 10 * SECOND
    assert [point.ts for point in result.series[0].points] == [3 * SECOND]


def test_end_before_start_yields_one_point():
    store = FakeStore({COUNTER: [(3 * SECOND, 7.0)]})
    result = Query(store).query(
        "http_requests_total", start=3 * SECOND, end=2 * SECOND, step=SECOND
    )
    assert [point.ts for point in result.series[0].points] == [3 * SECOND]


def test_default_step_is_span_over_500():
    store = FakeStore({"up": [(index * SECOND, 1.0) for index in range(0, 601, 6)]})
    result = Query(store).query("up", start=0, end=600 * SECOND)
    assert result.step == 600 * SECOND // 500


def test_default_step_is_never_below_one_second():
    store = FakeStore({"up": [(0, 1.0)]})
    result = Query(store).query("up", start=0, end=10 * SECOND)
    assert result.step == MIN_STEP_NS


def test_default_step_for_a_zero_span():
    store = FakeStore({"up": [(0, 1.0)]})
    result = Query(store).query("up", start=0, end=0)
    assert result.step == MIN_STEP_NS
    assert [point.ts for point in result.series[0].points] == [0]


def test_grid_is_capped_with_a_warning():
    store = FakeStore({"up": [(0, 1.0)]})
    result = Query(store).query("up", start=0, end=MAX_GRID_POINTS + 1, step=1)
    assert result.warnings == ["grid truncated to %d points" % MAX_GRID_POINTS]
    # The cap is on the number of grid points, not on the returned values; a
    # 1ns grid over 100001ns still lies entirely inside the 300s lookback, so
    # every clamped point carries the single sample.
    points = result.series[0].points
    assert len(points) == MAX_GRID_POINTS
    assert points[0].ts == 0
    assert points[-1].ts == (MAX_GRID_POINTS - 1)
    assert all(point.value == pytest.approx(1.0) for point in points)


def test_non_positive_step_is_rejected():
    with pytest.raises(QueryError):
        Query(FakeStore({})).query("up", start=0, end=SECOND, step=0)


# --------------------------------------------------------------------------
# half-open windows
# --------------------------------------------------------------------------


def test_instant_selector_window_includes_the_instant_and_excludes_the_edge():
    # One sample exactly at the grid point, one exactly one lookback earlier.
    store = FakeStore(
        {
            "up": [
                (0, 1.0),  # = t - lookback, must be excluded
                (300 * SECOND, 2.0),  # = t, must be included
            ]
        }
    )
    result = Query(store).query("up", start=300 * SECOND, end=300 * SECOND, step=SECOND)
    assert result.series[0].points[0].value == pytest.approx(2.0)
    # Drop the newest sample: the older one sits on the excluded edge, so the
    # grid point has no value at all.
    store = FakeStore({"up": [(0, 1.0)]})
    result = Query(store).query("up", start=300 * SECOND, end=300 * SECOND, step=SECOND)
    assert result.is_empty


def test_range_window_is_half_open_on_both_edges():
    # t = 600s, range 300s -> window (300, 600].
    samples = [
        (299 * SECOND, 1.0),  # before the window
        (300 * SECOND, 2.0),  # exactly t - range: excluded
        (450 * SECOND, 3.0),  # inside
        (600 * SECOND, 4.0),  # exactly t: included
        (601 * SECOND, 5.0),  # after t
    ]
    store = FakeStore({"up": samples})
    result = Query(store).query(
        "count_over_time(up[300s])", start=600 * SECOND, end=600 * SECOND, step=SECOND
    )
    # 2.0 is excluded, so 3.0 and 4.0 remain.
    assert result.series[0].points[0].value == pytest.approx(2.0)


def test_range_window_edge_included_alone():
    store = FakeStore({"up": [(600 * SECOND, 4.0)]})
    result = Query(store).query(
        "count_over_time(up[300s])", start=600 * SECOND, end=600 * SECOND, step=SECOND
    )
    assert result.series[0].points[0].value == pytest.approx(1.0)


def test_range_window_edge_excluded_alone():
    store = FakeStore({"up": [(300 * SECOND, 4.0)]})
    result = Query(store).query(
        "count_over_time(up[300s])", start=600 * SECOND, end=600 * SECOND, step=SECOND
    )
    assert result.is_empty


def test_instant_selector_lookback_is_five_minutes():
    store = FakeStore({"up": [(0, 1.0), (250 * SECOND, 2.0)]})
    result = Query(store).query("up", start=300 * SECOND, end=300 * SECOND, step=SECOND)
    # 250s ago is inside the 300s lookback.
    assert result.series[0].points[0].value == pytest.approx(2.0)
    assert DEFAULT_LOOKBACK == 5 * MINUTE


def test_instant_selector_ignores_a_stale_sample():
    store = FakeStore({"up": [(0, 1.0)]})
    result = Query(store).query("up", start=301 * SECOND, end=301 * SECOND, step=SECOND)
    assert result.is_empty


# --------------------------------------------------------------------------
# range functions through the query engine
# --------------------------------------------------------------------------


def test_rate_over_a_counter():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(11)]})
    result = Query(store).query(
        'rate(http_requests_total{job="api"}[3s])', start=4 * SECOND, end=4 * SECOND, step=SECOND
    )
    assert result.series[0].points[0].value == pytest.approx(1.0)


def test_rate_handles_a_counter_reset():
    store = FakeStore({COUNTER: [(0, 10.0), (SECOND, 20.0), (2 * SECOND, 5.0), (3 * SECOND, 15.0)]})
    result = Query(store).query(
        'rate(http_requests_total{job="api"}[3s])', start=3 * SECOND, end=3 * SECOND, step=SECOND
    )
    # The window is half-open ``(0s, 3s]``, so the sample at 0s is excluded.
    # Inside: 20 -> 5 is a reset (counts as +5), then 5 -> 15 is +10, so the
    # observed increase is 15 over a 2s span: 7.5 per second.
    assert result.series[0].points[0].value == pytest.approx(7.5)


def test_rate_excludes_the_window_edge():
    store = FakeStore({COUNTER: [(0, 100.0), (SECOND, 1.0), (2 * SECOND, 2.0), (3 * SECOND, 3.0)]})
    result = Query(store).query(
        'rate(http_requests_total{job="api"}[3s])', start=3 * SECOND, end=3 * SECOND, step=SECOND
    )
    # Had the 100 at 0s been inside, the reset would add 100; excluded, the
    # three remaining samples give a steady 1/s.
    assert result.series[0].points[0].value == pytest.approx(1.0)


def test_rate_with_a_single_sample_is_nan():
    store = FakeStore({COUNTER: [(4 * SECOND, 9.0)]})
    result = Query(store).query(
        'rate(http_requests_total{job="api"}[5s])', start=4 * SECOND, end=4 * SECOND, step=SECOND
    )
    assert math.isnan(result.series[0].points[0].value)


def test_increase_is_extrapolated_to_the_window():
    # Samples 1s apart, a 10s window ``(-5s, 5s]``: the head slack is 9s but
    # may not exceed one average interval (1s), and the tail slack is 0, so the
    # observed increase of 1 is scaled by (1 + 1 + 0) / 1.
    store = FakeStore({COUNTER: [(4 * SECOND, 0.0), (5 * SECOND, 1.0)]})
    result = Query(store).query(
        'increase(http_requests_total{job="api"}[10s])',
        start=5 * SECOND,
        end=5 * SECOND,
        step=SECOND,
    )
    assert result.series[0].points[0].value == pytest.approx(2.0)


def test_increase_clamps_the_head_slack_to_one_interval():
    # Samples at 1s and 5s in the window ``(0s, 5s]``: the head slack is 1s,
    # exactly one average interval, so the observed increase of 4 is scaled
    # by (4 + 1 + 0) / 4.
    store = FakeStore({COUNTER: [(SECOND, 0.0), (5 * SECOND, 4.0)]})
    result = Query(store).query(
        'increase(http_requests_total{job="api"}[5s])',
        start=5 * SECOND,
        end=5 * SECOND,
        step=SECOND,
    )
    assert result.series[0].points[0].value == pytest.approx(5.0)


def test_increase_matches_the_observed_delta_when_the_window_is_covered():
    store = FakeStore(
        {
            COUNTER: [
                (0, 0.0),
                (SECOND, 1.0),
                (2 * SECOND, 2.0),
                (3 * SECOND, 3.0),
                (4 * SECOND, 4.0),
            ]
        }
    )
    result = Query(store).query(
        'increase(http_requests_total{job="api"}[4s])',
        start=4 * SECOND,
        end=4 * SECOND,
        step=SECOND,
    )
    # Samples exactly fill ``(0s, 4s]``: 0 -> 4 is +4 with no slack to add.
    assert result.series[0].points[0].value == pytest.approx(4.0)


def test_deriv_and_delta_through_the_engine():
    store = FakeStore({COUNTER: [(0, 0.0), (SECOND, 2.0), (2 * SECOND, 4.0)]})
    deriv_result = Query(store).query(
        'deriv(http_requests_total{job="api"}[3s])', start=2 * SECOND, end=2 * SECOND, step=SECOND
    )
    assert deriv_result.series[0].points[0].value == pytest.approx(2.0)
    delta_result = Query(store).query(
        'delta(http_requests_total{job="api"}[3s])', start=2 * SECOND, end=2 * SECOND, step=SECOND
    )
    assert delta_result.series[0].points[0].value == pytest.approx(4.0)


def test_over_time_family_through_the_engine():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(5)]})
    cases = {
        "sum_over_time": 10.0,  # 0+1+2+3+4
        "avg_over_time": 2.0,
        "min_over_time": 0.0,
        "max_over_time": 4.0,
        "count_over_time": 5.0,
        "last_over_time": 4.0,
    }
    for name, expected in cases.items():
        result = Query(store).query(
            '%s(http_requests_total{job="api"}[5s])' % name,
            start=4 * SECOND,
            end=4 * SECOND,
            step=SECOND,
        )
        assert result.series[0].points[0].value == pytest.approx(expected)


def test_stddev_over_time_through_the_engine():
    store = FakeStore(
        {
            COUNTER: [
                (index * SECOND, float(value)) for index, value in enumerate([2.0, 4.0, 4.0, 4.0])
            ]
        }
    )
    result = Query(store).query(
        'stddev_over_time(http_requests_total{job="api"}[4s])',
        start=3 * SECOND,
        end=3 * SECOND,
        step=SECOND,
    )
    assert result.series[0].points[0].value == pytest.approx(math.sqrt(0.75))


def test_quantile_over_time_through_the_engine():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(4)]})
    result = Query(store).query(
        'quantile_over_time(0.5, http_requests_total{job="api"}[4s])',
        start=3 * SECOND,
        end=3 * SECOND,
        step=SECOND,
    )
    assert result.series[0].points[0].value == pytest.approx(1.5)


def test_range_function_needs_a_range_selector():
    store = counter_store()
    with pytest.raises(AggregationError) as info:
        Query(store).query("rate(http_requests_total)", start=0, end=SECOND, step=SECOND)
    assert "needs a range selector" in str(info.value)


def test_range_function_rejects_a_bare_number():
    with pytest.raises(AggregationError):
        Query(FakeStore({})).query("rate(5)", start=0, end=SECOND, step=SECOND)


def test_scalar_function_rejects_a_range_selector():
    store = counter_store()
    with pytest.raises(AggregationError) as info:
        Query(store).query("abs(http_requests_total[5m])", start=0, end=SECOND, step=SECOND)
    assert "does not accept a range selector" in str(info.value)


def test_scalar_functions_apply_per_sample():
    store = FakeStore({"up": [(0, -4.0), (SECOND, 9.0)]})
    result = Query(store).query("sqrt(up)", start=0, end=SECOND, step=SECOND)
    values = result.series[0].values()
    assert math.isnan(values[0])
    assert values[1] == pytest.approx(3.0)


def test_scalar_function_of_a_constant():
    result = Query(FakeStore({})).query("abs(-7)", start=0, end=0)
    assert result.series[0].points[0].value == pytest.approx(7.0)
    assert result.series[0].name == ""


def test_clamp_functions_through_the_engine():
    store = FakeStore({"up": [(0, -4.0), (SECOND, 9.0)]})
    low = Query(store).query("clamp_min(up, 0)", start=0, end=SECOND, step=SECOND)
    assert low.series[0].values() == [pytest.approx(0.0), pytest.approx(9.0)]
    high = Query(store).query("clamp_max(up, 5)", start=0, end=SECOND, step=SECOND)
    assert high.series[0].values() == [pytest.approx(-4.0), pytest.approx(5.0)]


def test_bare_range_selector_is_rejected():
    with pytest.raises(QueryError) as info:
        Query(counter_store()).query("http_requests_total[5m]", start=0, end=SECOND, step=SECOND)
    assert "only valid as the argument" in str(info.value)


# --------------------------------------------------------------------------
# aggregations
# --------------------------------------------------------------------------


def test_sum_by_names_the_series_after_its_labels():
    result = Query(counter_store()).query(
        "sum by (job) (http_requests_total)", start=0, end=2 * SECOND, step=2 * SECOND
    )
    assert [series.name for series in result.series] == ['{job="api"}', '{job="web"}']
    assert all(series.metric == "" for series in result.series)
    assert result.series[0].values() == [0.0, 2.0]


def test_sum_by_keeps_every_listed_label():
    store = FakeStore(
        {
            'up{job="api",env="prod",zone="a"}': [(0, 1.0)],
            'up{job="api",env="prod",zone="b"}': [(0, 2.0)],
        }
    )
    result = Query(store).query("sum by (zone, env, job) (up)", start=0, end=0)
    # ``zone`` is part of the grouping, so the two series stay separate groups;
    # label names inside a group name are sorted, and the metric name is gone.
    assert [series.name for series in result.series] == [
        '{env="prod", job="api", zone="a"}',
        '{env="prod", job="api", zone="b"}',
    ]
    assert [series.values() for series in result.series] == [[1.0], [2.0]]


def test_sum_by_collapses_series_that_share_the_grouped_labels():
    store = FakeStore(
        {
            'up{job="api",env="prod",zone="a"}': [(0, 1.0)],
            'up{job="api",env="prod",zone="b"}': [(0, 2.0)],
        }
    )
    result = Query(store).query("sum by (env, job) (up)", start=0, end=0)
    assert [series.name for series in result.series] == ['{env="prod", job="api"}']
    assert result.series[0].values() == [3.0]


def test_ungrouped_aggregation_is_named_with_empty_braces():
    result = Query(counter_store()).query("sum(http_requests_total)", start=0, end=0)
    assert result.series[0].name == "{}"
    assert result.series[0].points[0].value == pytest.approx(0.0)


def test_without_drops_the_listed_labels():
    store = FakeStore(
        {
            'up{job="api",instance="a"}': [(0, 1.0)],
            'up{job="api",instance="b"}': [(0, 2.0)],
            'up{job="web",instance="c"}': [(0, 4.0)],
        }
    )
    result = Query(store).query("sum without (instance) (up)", start=0, end=0)
    assert [series.name for series in result.series] == ['{job="api"}', '{job="web"}']
    assert result.series[0].points[0].value == pytest.approx(3.0)


def test_without_everything_collapses_to_one_group():
    store = FakeStore(
        {
            'up{job="api",instance="a"}': [(0, 1.0)],
            'up{job="web",instance="b"}': [(0, 4.0)],
        }
    )
    result = Query(store).query("sum without (job, instance) (up)", start=0, end=0)
    assert len(result.series) == 1
    assert result.series[0].name == "{}"
    assert result.series[0].points[0].value == pytest.approx(5.0)


def test_by_unknown_label_yields_one_empty_group():
    result = Query(counter_store()).query("sum by (nope) (http_requests_total)", start=0, end=0)
    assert [series.name for series in result.series] == ["{}"]


def test_count_and_avg_aggregations():
    result = Query(counter_store()).query("count(http_requests_total)", start=0, end=0)
    assert result.series[0].points[0].value == pytest.approx(2.0)
    avg = Query(counter_store()).query(
        "avg by (job) (http_requests_total)", start=0, end=2 * SECOND, step=2 * SECOND
    )
    assert avg.series[0].values() == [0.0, 2.0]
    assert avg.series[1].values() == [0.0, 4.0]


def test_stddev_aggregation_is_the_population_stddev():
    store = FakeStore(
        {
            'up{a="1"}': [(0, 2.0)],
            'up{a="2"}': [(0, 4.0)],
            'up{a="3"}': [(0, 4.0)],
            'up{a="4"}': [(0, 4.0)],
        }
    )
    result = Query(store).query("stddev(up)", start=0, end=0)
    assert result.series[0].points[0].value == pytest.approx(math.sqrt(0.75))


def test_quantile_aggregation_takes_the_quantile_first():
    store = FakeStore(
        {
            'up{a="1"}': [(0, 1.0)],
            'up{a="2"}': [(0, 2.0)],
            'up{a="3"}': [(0, 3.0)],
        }
    )
    result = Query(store).query("quantile(0.5, up)", start=0, end=0)
    assert result.series[0].points[0].value == pytest.approx(2.0)


def test_instant_lookback_carries_a_sample_forward_between_grid_points():
    store = FakeStore(
        {
            'up{job="api"}': [(0, 1.0)],
            'up{job="web"}': [(2 * SECOND, 3.0)],
        }
    )
    result = Query(store).query("sum by (job) (up)", start=0, end=2 * SECOND, step=2 * SECOND)
    assert [series.name for series in result.series] == ['{job="api"}', '{job="web"}']
    # The api sample at 0s is still inside the 300s lookback at 2s, so that
    # group carries a value at both grid points; the web group only appears
    # once its own sample exists.
    assert [point.ts for point in result.series[0].points] == [0, 2 * SECOND]
    assert result.series[0].values() == [1.0, 1.0]
    assert [point.ts for point in result.series[1].points] == [2 * SECOND]
    assert result.series[1].values() == [3.0]


def test_aggregation_drops_a_group_whose_samples_left_the_lookback():
    store = FakeStore({'up{job="api"}': [(0, 1.0)]})
    result = Query(store).query("sum by (job) (up)", start=0, end=600 * SECOND, step=300 * SECOND)
    # The instant window is ``(t - 300s, t]``, half-open at the left edge: the
    # sample at 0s is inside at t=0 but lies exactly on the excluded edge at
    # t=300s, and is long gone at t=600s. The group therefore has one point.
    assert [point.ts for point in result.series[0].points] == [0]
    assert result.series[0].values() == [1.0]
    assert [series.name for series in result.series] == ['{job="api"}']


def test_instant_lookback_left_edge_is_exclusive():
    store = FakeStore({"up": [(0, 1.0), (300 * SECOND, 2.0)]})
    result = Query(store).query("up", start=300 * SECOND, end=300 * SECOND)
    # At t=300s the window is (0s, 300s]: the older sample sits on the boundary
    # and is skipped, so the newer one is the value.
    assert result.series[0].values() == [2.0]


def test_aggregation_over_a_constant():
    store = FakeStore({})
    # A number is not an ``expr`` in the grammar, so it cannot be aggregated;
    # it is only legal as a function argument.
    with pytest.raises(QueryError) as info:
        Query(store).query("sum(5)", start=0, end=2 * SECOND, step=SECOND)
    assert "unexpected '5'" in str(info.value)


def test_scalar_function_yields_a_constant_series():
    result = Query(FakeStore({})).query("abs(5)", start=0, end=2 * SECOND, step=SECOND)
    assert result.series[0].values() == [5.0, 5.0, 5.0]
    assert result.series[0].name == ""


# --------------------------------------------------------------------------
# topk / bottomk
# --------------------------------------------------------------------------


def test_topk_keeps_original_names_and_takes_the_largest():
    result = Query(counter_store()).query(
        "topk(1, http_requests_total)", start=0, end=4 * SECOND, step=4 * SECOND
    )
    # At 0s both are 0.0 and the first wins the tie; at 4s web (8) beats api (4).
    by_name = {series.name: series.values() for series in result.series}
    assert set(by_name) == {COUNTER, COUNTER_WEB}
    assert by_name[COUNTER] == [0.0]
    assert by_name[COUNTER_WEB] == [8.0]


def test_bottomk_takes_the_smallest():
    result = Query(counter_store()).query(
        "bottomk(1, http_requests_total)", start=0, end=4 * SECOND, step=4 * SECOND
    )
    # Both series are 0.0 at 0s and the earlier one wins the tie; at 4s api (4)
    # is below web (8), so api is the only series selected at both grid points
    # and keeps its full original name.
    assert [series.name for series in result.series] == [COUNTER]
    assert result.series[0].metric == "http_requests_total"
    assert result.series[0].labels == {"job": "api", "instance": "a"}
    assert result.series[0].values() == [0.0, 4.0]


def test_topk_larger_than_the_input_keeps_everything():
    result = Query(counter_store()).query("topk(10, http_requests_total)", start=0, end=0)
    assert len(result.series) == 2


def test_topk_with_zero_selects_nothing():
    result = Query(counter_store()).query("topk(0, http_requests_total)", start=0, end=0)
    assert result.is_empty


def test_topk_rejects_a_fractional_k():
    with pytest.raises(AggregationError):
        Query(counter_store()).query("topk(1.5, http_requests_total)", start=0, end=0)


def test_topk_rejects_a_negative_k():
    with pytest.raises(AggregationError):
        Query(counter_store()).query("topk(-1, http_requests_total)", start=0, end=0)


def test_topk_ignores_nan_values():
    store = FakeStore(
        {
            'up{a="1"}': [(0, float("nan"))],
            'up{a="2"}': [(0, 3.0)],
        }
    )
    result = Query(store).query("topk(1, up)", start=0, end=0)
    assert [series.name for series in result.series] == ['up{a="2"}']


# --------------------------------------------------------------------------
# result assembly, limits, warnings
# --------------------------------------------------------------------------


def test_limit_truncates_and_warns():
    result = Query(counter_store()).query("http_requests_total", start=0, end=0, limit=1)
    assert len(result.series) == 1
    assert "series limit reached" in result.warnings


def test_limit_larger_than_the_result_does_not_warn():
    result = Query(counter_store()).query("http_requests_total", start=0, end=0, limit=5)
    assert len(result.series) == 2
    assert result.warnings == []


def test_negative_limit_is_rejected():
    with pytest.raises(QueryError):
        Query(counter_store()).query("up", start=0, end=0, limit=-1)


def test_max_series_truncates_and_warns():
    store = counter_store()
    result = Query(store, max_series=1).query("http_requests_total", start=0, end=0)
    assert len(result.series) == 1
    assert any("series limit reached" in warning for warning in result.warnings)


def test_max_series_must_be_positive():
    with pytest.raises(QueryError):
        Query(FakeStore({}), max_series=0)


def test_empty_store_yields_an_empty_result():
    result = Query(FakeStore({})).query("up", start=0, end=SECOND, step=SECOND)
    assert result.series == []
    assert result.is_empty
    assert result.expr == "up"


def test_series_without_samples_is_dropped():
    store = FakeStore({"up": []})
    result = Query(store).query("up", start=0, end=0)
    assert result.is_empty


def test_store_meta_with_only_a_name_is_understood():
    store = FakeStore({"up": [(0, 1.0)]})
    store.series = lambda: [NameOnlyMeta('up{job="api"}')]  # type: ignore[method-assign]
    result = Query(store).query("up", start=0, end=0)
    assert result.series[0].metric == "up"
    assert result.series[0].labels == {"job": "api"}


def test_store_returning_none_for_series_is_tolerated():
    store = FakeStore({})
    store.series = lambda: None  # type: ignore[method-assign]
    result = Query(store).query("up", start=0, end=0)
    assert result.is_empty


# --------------------------------------------------------------------------
# select()
# --------------------------------------------------------------------------


def test_select_returns_raw_points():
    result = Query(counter_store()).select("http_requests_total")
    assert len(result) == 2
    assert result[0].name == COUNTER
    assert result[0].metric == "http_requests_total"
    assert result[0].labels == {"job": "api", "instance": "a"}
    assert len(result[0].points) == 11
    assert result[0].points[0] == Point(0, 0.0)


def test_select_honours_the_half_open_range():
    result = Query(counter_store()).select(COUNTER, start=SECOND, end=3 * SECOND)
    assert [point.ts for point in result[0].points] == [SECOND, 2 * SECOND]


def test_select_with_only_a_start():
    result = Query(counter_store()).select(COUNTER, start=9 * SECOND)
    assert [point.ts for point in result[0].points] == [9 * SECOND, 10 * SECOND]


def test_select_limit_truncates_series():
    assert len(Query(counter_store()).select("http_requests_total", limit=1)) == 1
    assert Query(counter_store()).select("http_requests_total", limit=0) == []


def test_select_rejects_a_negative_limit():
    with pytest.raises(QueryError):
        Query(counter_store()).select("up", limit=-2)


def test_select_rejects_a_non_selector():
    with pytest.raises(QueryError):
        Query(counter_store()).select("sum(up)")


def test_select_rejects_a_range_selector():
    with pytest.raises(QueryError):
        Query(counter_store()).select("up[5m]")


def test_select_collapses_duplicate_timestamps():
    store = FakeStore({"up": [(0, 1.0), (SECOND, 2.0)]})
    store.data["up"].insert(1, (0, 9.0))
    result = Query(store).select("up")
    assert result[0].points == [Point(0, 9.0), Point(SECOND, 2.0)]


def test_select_skips_series_without_points():
    store = FakeStore({"up": [], "down": [(0, 1.0)]})
    result = Query(store).select('{__name__=~"up|down"}')
    assert [series.name for series in result] == ["down"]


def test_select_filters_by_matcher():
    result = Query(counter_store()).select('http_requests_total{job="web"}')
    assert [series.name for series in result] == [COUNTER_WEB]


# --------------------------------------------------------------------------
# instant()
# --------------------------------------------------------------------------


def test_instant_uses_the_last_sample():
    store = FakeStore({COUNTER: [(index * SECOND, float(index)) for index in range(11)]})
    result = Query(store).instant('http_requests_total{job="api"}', at=10 * SECOND)
    assert result.series[0].points[0].value == pytest.approx(10.0)
    assert result.series[0].points[0].ts == 10 * SECOND


def test_instant_defaults_to_now():
    store = FakeStore({COUNTER: [(1, 5.0)]})
    result = Query(store).instant('http_requests_total{job="api"}')
    assert result.step is None
    assert result.series == []  # a 1970 sample is far outside the lookback


def test_instant_records_a_single_grid_point():
    store = FakeStore({COUNTER: [(5 * SECOND, 3.0)]})
    result = Query(store).instant('http_requests_total{job="api"}', at=5 * SECOND)
    assert result.start == result.end == 5 * SECOND
    assert result.step is None


def test_instant_rejects_a_non_positive_lookback():
    with pytest.raises(QueryError):
        Query(counter_store()).instant("up", at=0, lookback=0)


def test_instant_supports_aggregation():
    store = FakeStore({COUNTER: [(0, 1.0)], COUNTER_WEB: [(0, 2.0)]})
    result = Query(store).instant("sum(http_requests_total)", at=0)
    assert result.series[0].name == "{}"
    assert result.series[0].points[0].value == pytest.approx(3.0)


def test_instant_supports_range_functions():
    store = FakeStore({COUNTER: [(0, 0.0), (SECOND, 5.0)]})
    result = Query(store).instant("rate(http_requests_total[2s])", at=SECOND)
    assert result.series[0].points[0].value == pytest.approx(5.0)


# --------------------------------------------------------------------------
# to_dict / JSON safety
# --------------------------------------------------------------------------


def test_point_and_series_to_dict():
    point = Point(1_700_000_000_000_000_000, 2.5)
    assert point.to_dict() == {"ts": 1_700_000_000_000_000_000, "value": 2.5}
    series = Series("up", "up", {"job": "api"}, [point])
    assert series.to_dict() == {
        "name": "up",
        "metric": "up",
        "labels": {"job": "api"},
        "points": [{"ts": 1_700_000_000_000_000_000, "value": 2.5}],
    }
    assert series.values() == [2.5]
    assert len(series) == 1


def test_result_to_dict_shape():
    result = Query(counter_store()).query("http_requests_total", start=0, end=0, limit=1)
    payload = result.to_dict()
    assert set(payload) == {"expr", "start", "end", "step", "warnings", "series"}
    assert payload["expr"] == "http_requests_total"
    assert isinstance(payload["start"], int)
    assert isinstance(payload["end"], int)
    assert isinstance(payload["step"], int)
    assert isinstance(payload["warnings"], list)
    assert set(payload["series"][0]) == {"name", "metric", "labels", "points"}
    assert isinstance(payload["series"][0]["points"][0]["ts"], int)


def test_result_to_dict_survives_json():
    # Use a wide window so every grid point has at least two samples and the
    # rate is a finite number.
    result = Query(counter_store()).query(
        "rate(http_requests_total[5s])", start=0, end=2 * SECOND, step=SECOND
    )
    text = json.dumps(result.to_dict())
    reloaded = json.loads(text)
    assert reloaded["series"][0]["points"][0]["ts"] == 0
    # At 0s only the sample at 0s is inside ``(-5s, 0]``, so the rate is nan,
    # which the wire form renders as JSON ``null``.
    assert reloaded["series"][0]["points"][0]["value"] is None
    assert reloaded["series"][0]["points"][1]["value"] == pytest.approx(1.0)


def test_nan_values_become_json_null():
    store = FakeStore({COUNTER: [(4 * SECOND, 9.0)]})
    result = Query(store).query(
        "rate(http_requests_total[5s])", start=4 * SECOND, end=4 * SECOND, step=SECOND
    )
    # The engine keeps nan in memory ...
    assert math.isnan(result.series[0].points[0].value)
    # ... but the wire form uses null so the payload is valid strict JSON.
    payload = result.to_dict()
    assert payload["series"][0]["points"][0]["value"] is None
    text = json.dumps(payload)
    assert "NaN" not in text
    assert "null" in text
    assert json.loads(text)["series"][0]["points"][0]["value"] is None


def test_infinite_values_become_json_null():
    values = [
        p.to_dict()["value"]
        for p in (Point(0, float("inf")), Point(1, float("-inf")), Point(2, 3.5))
    ]
    assert values == [None, None, 3.5]


def test_result_is_empty_property():
    assert Query(FakeStore({})).query("up", start=0, end=0).is_empty
    assert not Query(counter_store()).query("http_requests_total", start=0, end=0).is_empty


def test_query_result_is_a_plain_dataclass():
    result = QueryResult("up", 0, 1, 1, [], [])
    assert result.to_dict()["series"] == []
    assert result.warnings == []


# --------------------------------------------------------------------------
# duck typing
# --------------------------------------------------------------------------


def test_query_only_needs_series_and_read():
    class Minimal:
        def series(self):
            return [FakeMeta("up")]

        def read(self, name, *, start=None, end=None):
            return [(0, 1.0)]

    result = Query(Minimal()).query("up", start=0, end=0)
    assert result.series[0].points[0].value == pytest.approx(1.0)


def test_store_read_is_called_once_per_series():
    store = counter_store()
    Query(store).query("http_requests_total", start=0, end=10 * SECOND, step=SECOND)
    by_name = {}
    for name, _start, _end in store.reads:
        by_name[name] = by_name.get(name, 0) + 1
    assert by_name == {COUNTER: 1, COUNTER_WEB: 1}


def test_store_read_receives_a_window_covering_the_grid():
    store = counter_store()
    Query(store).query("up", start=5 * SECOND, end=6 * SECOND, step=SECOND)
    # Nothing matches `up`, so the counters are never read.
    assert store.reads == []

    store = counter_store()
    Query(store).query("http_requests_total", start=5 * SECOND, end=6 * SECOND, step=SECOND)
    reads = {name: (start, end) for name, start, end in store.reads}
    first_start, first_end = reads[COUNTER]
    assert first_start == 5 * SECOND - DEFAULT_LOOKBACK
    assert first_end == 6 * SECOND + 1


def test_unsorted_store_output_is_sorted_defensively():
    class Unsorted:
        def series(self):
            return [FakeMeta("up")]

        def read(self, name, *, start=None, end=None):
            return [(2 * SECOND, 2.0), (0, 0.0), (SECOND, 1.0)]

    result = Query(Unsorted()).query("up", start=2 * SECOND, end=2 * SECOND, step=SECOND)
    assert result.series[0].points[0].value == pytest.approx(2.0)


def test_match_to_dict_and_validation():
    assert Match("job", "=", "api").to_dict() == {
        "label": "job",
        "op": "=",
        "value": "api",
    }
    with pytest.raises(QueryError):
        Match("job", ">", "api")


def test_match_reuses_a_precompiled_regex():
    compiled = re.compile("^api$")
    matcher = Match("job", "=~", "api", compiled)
    assert matcher.matches({"job": "api"}, "up") is True
    assert matcher.matches({"job": "api2"}, "up") is False


def test_vector_selector_matches_and_has_range():
    selector = VectorSelector("up", (Match("job", "=", "api"),), SECOND)
    assert selector.has_range is True
    assert selector.matches('up{job="api"}') is True
    assert selector.matches('up{job="web"}') is False
    assert VectorSelector("up", (), None).has_range is False
