"""Unit tests for :mod:`granuledb.aggregate`.

Everything here is pure arithmetic: samples go in, floats come out.  The tests
pin the Prometheus-flavoured edge cases (counter resets, degenerate spans,
empty windows, extrapolation clamping) that the query engine relies on.
"""

import math
import statistics

import pytest

from granuledb.aggregate import (
    AGGREGATORS,
    FUNCTIONS,
    NS_PER_SECOND,
    RANGE_FUNCTIONS,
    abs_value,
    aggregate,
    avg_over_time,
    clamp_max_value,
    clamp_min_value,
    count_over_time,
    delta,
    deriv,
    extrapolated_rate,
    increase,
    irate,
    last_over_time,
    max_over_time,
    min_over_time,
    quantile_over_time,
    rate,
    sqrt_value,
    stddev_over_time,
    sum_over_time,
)
from granuledb.errors import AggregationError

SECOND = NS_PER_SECOND

# ``(seconds, value)`` pairs, as helpers shorten most test bodies.


def at_seconds(pairs):
    """Turn ``[(seconds, value), ...]`` into ``[(ns, value), ...]``."""
    return [(int(seconds * SECOND), float(value)) for seconds, value in pairs]


def evenly(*values):
    """One sample per second, starting at epoch zero."""
    return [(index * SECOND, float(value)) for index, value in enumerate(values)]


def is_nan(value):
    """True when *value* is a float ``nan``."""
    return isinstance(value, float) and math.isnan(value)


# --------------------------------------------------------------------------
# rate family
# --------------------------------------------------------------------------


def test_rate_of_a_linear_counter():
    samples = evenly(0, 10, 20, 30)
    assert rate(samples) == pytest.approx(10.0)


def test_rate_uses_the_whole_span_not_the_sample_count():
    samples = at_seconds([(0, 0), (4, 8)])
    assert rate(samples) == pytest.approx(2.0)


def test_rate_handles_a_counter_reset():
    # 10 -> 20 (+10), reset to 5 (+5), 5 -> 15 (+10): 25 over 3 seconds.
    samples = evenly(10, 20, 5, 15)
    assert rate(samples) == pytest.approx(25.0 / 3.0)


def test_rate_of_a_single_sample_is_nan():
    assert is_nan(rate(evenly(7)))


def test_rate_of_no_samples_is_nan():
    assert is_nan(rate([]))


def test_rate_with_a_zero_span_is_nan():
    assert is_nan(rate([(5 * SECOND, 1.0), (5 * SECOND, 9.0)]))


def test_rate_ignores_nan_pairs():
    samples = [(0, 1.0), (SECOND, float("nan")), (2 * SECOND, 5.0)]
    # The 1.0 -> nan and nan -> 5.0 pairs both drop out, so nothing accumulates.
    assert rate(samples) == 0.0


def test_irate_uses_only_the_last_two_samples():
    samples = evenly(0, 100, 110)
    assert irate(samples) == pytest.approx(10.0)


def test_irate_of_a_reset_counts_the_new_value():
    samples = evenly(50, 7)
    assert irate(samples) == pytest.approx(7.0)


def test_irate_degenerate_inputs():
    assert is_nan(irate(evenly(1)))
    assert is_nan(irate([]))
    assert is_nan(irate([(0, 1.0), (0, 2.0)]))


def test_increase_is_the_observed_increase():
    samples = evenly(0, 10, 20, 30)
    assert increase(samples) == pytest.approx(30.0)  # rate 10/s * 3s


def test_increase_embedded_in_a_counter_reset():
    samples = evenly(100, 110, 3)
    # +10 then a reset to 3: total observed increase 13.
    assert increase(samples) == pytest.approx(13.0)


def test_increase_degenerate_inputs():
    assert is_nan(increase(evenly(1)))
    assert is_nan(increase([]))


def test_delta_is_the_gauge_difference():
    assert delta(evenly(5, 1, 9)) == pytest.approx(4.0)
    assert delta(at_seconds([(0, -3), (10, 2)])) == pytest.approx(5.0)


def test_delta_degenerate_inputs():
    assert is_nan(delta(evenly(4)))
    assert is_nan(delta([]))


def test_deriv_is_the_least_squares_slope():
    assert deriv(evenly(0, 2, 4, 6)) == pytest.approx(2.0)
    assert deriv(at_seconds([(0, 0), (1, 1), (3, 3)])) == pytest.approx(1.0)
    assert deriv(evenly(9, 9, 9)) == pytest.approx(0.0)
    assert deriv(at_seconds([(0, 0), (2, -4), (4, -8)])) == pytest.approx(-2.0)


def test_deriv_degenerate_inputs():
    assert is_nan(deriv(evenly(1)))
    assert is_nan(deriv([]))
    assert is_nan(deriv([(7 * SECOND, 1.0), (7 * SECOND, 2.0)]))


# --------------------------------------------------------------------------
# *_over_time family
# --------------------------------------------------------------------------


def test_sum_over_time():
    assert sum_over_time(evenly(1, 2, 3, 4)) == pytest.approx(10.0)
    assert sum_over_time([]) == 0.0


def test_sum_over_time_uses_compensated_summation():
    # math.fsum is exact for these; a naive left-to-right sum is not.
    samples = [(index * SECOND, 1e100) for index in range(3)]
    samples.append((3 * SECOND, -1e100))
    samples.append((4 * SECOND, -1e100))
    assert sum_over_time(samples) == pytest.approx(1e100)


def test_avg_over_time():
    assert avg_over_time(evenly(1, 2, 3, 4)) == pytest.approx(2.5)
    assert is_nan(avg_over_time([]))


def test_min_and_max_over_time():
    samples = evenly(4, -2, 9, 0)
    assert min_over_time(samples) == pytest.approx(-2.0)
    assert max_over_time(samples) == pytest.approx(9.0)
    assert is_nan(min_over_time([]))
    assert is_nan(max_over_time([]))


def test_count_over_time():
    assert count_over_time(evenly(5, 5, 5)) == 3.0
    assert count_over_time([]) == 0.0


def test_last_over_time():
    assert last_over_time(evenly(1, 2, 3)) == pytest.approx(3.0)
    assert is_nan(last_over_time([]))


def test_stddev_over_time_matches_population_stddev():
    values = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
    samples = [(index * SECOND, value) for index, value in enumerate(values)]
    assert stddev_over_time(samples) == pytest.approx(statistics.pstdev(values))
    assert stddev_over_time(evenly(3)) == pytest.approx(0.0)
    assert is_nan(stddev_over_time([]))


def test_quantile_over_time_interpolates():
    samples = evenly(1, 2, 3, 4)
    assert quantile_over_time(samples, 0.0) == pytest.approx(1.0)
    assert quantile_over_time(samples, 1.0) == pytest.approx(4.0)
    assert quantile_over_time(samples, 0.5) == pytest.approx(2.5)
    # rank = 0.25 * 3 = 0.75 -> 1 + (2 - 1) * 0.75
    assert quantile_over_time(samples, 0.25) == pytest.approx(1.75)


def test_quantile_over_time_of_one_sample():
    assert quantile_over_time(evenly(42), 0.9) == pytest.approx(42.0)


def test_quantile_over_time_empty_is_nan_but_still_validates():
    assert is_nan(quantile_over_time([], 0.5))
    with pytest.raises(AggregationError):
        quantile_over_time([], 2.0)


def test_quantile_rejects_out_of_range_and_nan():
    for bad in (-0.1, 1.1, float("nan")):
        with pytest.raises(AggregationError):
            quantile_over_time(evenly(1, 2), bad)


# --------------------------------------------------------------------------
# scalar transforms
# --------------------------------------------------------------------------


def test_abs_value():
    assert abs_value(-3.5) == pytest.approx(3.5)
    assert abs_value(3.5) == pytest.approx(3.5)
    assert is_nan(abs_value(float("nan")))


def test_sqrt_value():
    assert sqrt_value(9) == pytest.approx(3.0)
    assert sqrt_value(0) == pytest.approx(0.0)
    assert is_nan(sqrt_value(-1))
    assert is_nan(sqrt_value(float("nan")))


def test_clamp_min_value():
    assert clamp_min_value(5, 3) == pytest.approx(5.0)
    assert clamp_min_value(1, 3) == pytest.approx(3.0)
    assert clamp_min_value(3, 3) == pytest.approx(3.0)
    assert is_nan(clamp_min_value(float("nan"), 3))


def test_clamp_max_value():
    assert clamp_max_value(1, 3) == pytest.approx(1.0)
    assert clamp_max_value(5, 3) == pytest.approx(3.0)
    assert clamp_max_value(3, 3) == pytest.approx(3.0)
    assert is_nan(clamp_max_value(float("nan"), 3))


# --------------------------------------------------------------------------
# extrapolation
# --------------------------------------------------------------------------


def test_extrapolated_rate_stretches_to_the_window():
    # Two samples 10s apart inside a 20s window, one average interval of slack
    # on each side: the whole window is covered.
    samples = at_seconds([(1, 0), (11, 10)])
    assert extrapolated_rate(samples, 0, 20 * SECOND) == pytest.approx(20.0)


def test_extrapolated_rate_clamps_each_side_to_one_interval():
    # 19s of unscraped head cannot be extrapolated across: only one average
    # interval is filled on each side, so 10 becomes 10 * 2 rather than 10 * 20.
    samples = at_seconds([(19, 0), (20, 10)])
    result = extrapolated_rate(samples, 0, 20 * SECOND)
    assert result == pytest.approx(20.0)
    assert result < 10.0 * 20.0


def test_extrapolated_rate_adds_one_interval_on_both_edges():
    # Observed 1 unit over 1s; one interval of slack on each edge -> 3 units.
    samples = at_seconds([(3, 0), (4, 1)])
    assert extrapolated_rate(samples, 0, 60 * SECOND) == pytest.approx(3.0)


def test_extrapolated_rate_equals_the_window_for_a_full_coverage():
    # Samples filling the window edge to edge get no extrapolation at all.
    samples = at_seconds([(0, 0), (5, 5), (10, 10)])
    assert extrapolated_rate(samples, 0, 10 * SECOND) == pytest.approx(10.0)


def test_extrapolated_rate_handles_a_reset():
    samples = at_seconds([(1, 100), (6, 110), (11, 4)])
    # +10 then a reset to 4 -> 14 observed over 10s inside a 10s window.
    assert extrapolated_rate(samples, 1 * SECOND, 11 * SECOND) == pytest.approx(14.0)


def test_extrapolated_rate_degenerate_inputs():
    assert is_nan(extrapolated_rate(at_seconds([(1, 1)]), 0, 10 * SECOND))
    assert is_nan(extrapolated_rate([], 0, 10 * SECOND))
    assert is_nan(extrapolated_rate(at_seconds([(1, 1), (2, 2)]), 5 * SECOND, 5 * SECOND))
    assert is_nan(extrapolated_rate(at_seconds([(1, 1), (1, 2)]), 0, 10 * SECOND))


def test_extrapolated_rate_head_and_tail_are_clamped_not_negative():
    # Samples sitting outside the window would make the head/tail negative;
    # they must be floored at zero instead of shrinking the extrapolation.
    samples = at_seconds([(0, 0), (10, 10)])
    assert extrapolated_rate(samples, 2 * SECOND, 8 * SECOND) == pytest.approx(10.0 * (10.0 / 10.0))


# --------------------------------------------------------------------------
# aggregate()
# --------------------------------------------------------------------------


def test_aggregate_sum_and_count_of_nothing_are_zero():
    assert aggregate("sum", []) == 0.0
    assert aggregate("count", []) == 0.0


def test_aggregate_needs_a_value_for_the_statistical_names():
    for name in ("avg", "min", "max", "stddev", "stddev_pop"):
        assert is_nan(aggregate(name, []))


def test_aggregate_basic_names():
    values = [1.0, 2.0, 3.0, 4.0]
    assert aggregate("sum", values) == pytest.approx(10.0)
    assert aggregate("avg", values) == pytest.approx(2.5)
    assert aggregate("min", values) == pytest.approx(1.0)
    assert aggregate("max", values) == pytest.approx(4.0)
    assert aggregate("count", values) == pytest.approx(4.0)
    assert aggregate("sum", [7.0]) == pytest.approx(7.0)


def test_aggregate_stddev_is_the_population_variant():
    values = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
    expected = statistics.pstdev(values)
    assert aggregate("stddev", values) == pytest.approx(expected)
    assert aggregate("stddev_pop", values) == pytest.approx(expected)
    assert aggregate("stddev", [3.0]) == pytest.approx(0.0)


def test_aggregate_quantile_interpolates():
    values = [4.0, 1.0, 3.0, 2.0]
    assert aggregate("quantile", values, quantile=0.5) == pytest.approx(2.5)
    assert aggregate("quantile", values, quantile=0.0) == pytest.approx(1.0)
    assert aggregate("quantile", values, quantile=1.0) == pytest.approx(4.0)
    assert is_nan(aggregate("quantile", [], quantile=0.5))


def test_aggregate_quantile_requires_a_valid_argument():
    with pytest.raises(AggregationError):
        aggregate("quantile", [1.0])
    with pytest.raises(AggregationError):
        aggregate("quantile", [], quantile=None)
    with pytest.raises(AggregationError):
        aggregate("quantile", [1.0], quantile=1.5)


def test_aggregate_rejects_unknown_names():
    with pytest.raises(AggregationError):
        aggregate("median", [1.0])


# --------------------------------------------------------------------------
# dispatch tables
# --------------------------------------------------------------------------


def test_every_range_function_is_a_public_function():
    assert RANGE_FUNCTIONS
    assert set(FUNCTIONS) >= RANGE_FUNCTIONS


def test_range_functions_accept_a_sample_sequence():
    samples = evenly(1, 2, 3)
    for name in sorted(RANGE_FUNCTIONS):
        function = FUNCTIONS[name]
        if name == "quantile_over_time":
            assert isinstance(function(samples, 0.5), float)
        else:
            assert isinstance(function(samples), float)


def test_scalar_functions_accept_a_value():
    for name in ("abs", "sqrt"):
        assert isinstance(FUNCTIONS[name](-2.0), float)
    assert FUNCTIONS["clamp_min"](-2.0, 0.0) == pytest.approx(0.0)
    assert FUNCTIONS["clamp_max"](-2.0, 0.0) == pytest.approx(-2.0)


def test_aggregators_table_covers_the_documented_names():
    assert set(AGGREGATORS) == {
        "sum",
        "avg",
        "min",
        "max",
        "count",
        "stddev",
        "stddev_pop",
        "quantile",
    }
    for name, key in AGGREGATORS.items():
        assert isinstance(name, str)
        assert isinstance(key, str)
