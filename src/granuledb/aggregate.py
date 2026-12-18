"""Pure numeric aggregation over ``(timestamp_ns, value)`` samples.

Every function in this module is a plain function over a sequence of samples:
no I/O, no store access, no mutation of its input.  This keeps the maths
trivially testable and reusable by the query engine, the CLI and the exporter.

Conventions that hold everywhere here:

* A *sample* is ``(ts, value)`` with ``ts`` an int in nanoseconds since the
  epoch (as produced by :mod:`granuledb.storage`) and ``value`` a float.
* Sample sequences passed in are assumed to be sorted by ascending ``ts``
  because :meth:`Store.read` guarantees it.  No coercion is performed.
* Degenerate inputs follow the Prometheus conventions documented per function:
  empty input yields ``0.0`` for the additive aggregations and ``nan`` for the
  ones that have no meaningful identity element.
* Standard deviations are *population* standard deviations
  (:func:`statistics.pstdev`): the samples inside one step of a query are the
  whole population, not a sample drawn from a larger one.
"""

from __future__ import annotations

import math
import statistics
from typing import Callable, Dict, FrozenSet, List, Sequence

from .errors import AggregationError

__all__ = [
    "AGGREGATORS",
    "FUNCTIONS",
    "NS_PER_SECOND",
    "RANGE_FUNCTIONS",
    "Sample",
    "abs_value",
    "aggregate",
    "avg_over_time",
    "clamp_max_value",
    "clamp_min_value",
    "count_over_time",
    "delta",
    "deriv",
    "extrapolated_rate",
    "increase",
    "irate",
    "last_over_time",
    "max_over_time",
    "min_over_time",
    "quantile_over_time",
    "rate",
    "sqrt_value",
    "stddev_over_time",
    "sum_over_time",
]

Sample = tuple[int, float]
"""One stored point: ``(timestamp_ns, value)``."""

NS_PER_SECOND: int = 1_000_000_000
"""Nanoseconds in one second, the unit every rate here returns."""

NAN: float = float("nan")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _span_seconds(samples: Sequence[Sample]) -> float:
    """Return the wall-clock span covered by *samples*, in seconds.

    Uses the first and the last sample only; requires at least two samples.
    """
    return (samples[-1][0] - samples[0][0]) / NS_PER_SECOND


def _values(samples: Sequence[Sample]) -> List[float]:
    """Return the values of *samples* as a plain list of floats."""
    return [float(value) for _, value in samples]


def _counter_increase(samples: Sequence[Sample]) -> float:
    """Total increase of a monotonically increasing counter.

    A value that decreases is treated as a counter reset: the old counter is
    assumed to have died and restarted at the new value, so the increase for
    that step is simply the new value (Prometheus' behaviour).  Pairs touching
    a ``nan`` contribute nothing.
    """
    total = 0.0
    for prev, cur in zip(samples, samples[1:]):
        previous_value = prev[1]
        current_value = cur[1]
        if math.isnan(previous_value) or math.isnan(current_value):
            continue
        if current_value >= previous_value:
            total += current_value - previous_value
        else:
            total += current_value
    return total


# --------------------------------------------------------------------------
# rate family
# --------------------------------------------------------------------------


def rate(samples: Sequence[Sample]) -> float:
    """Per-second rate of a counter over *samples*.

    Needs at least two samples and a non-zero span; otherwise ``nan``.
    Counter resets are handled by :func:`_counter_increase`.
    """
    if len(samples) < 2:
        return NAN
    span = _span_seconds(samples)
    if span <= 0.0:
        return NAN
    return _counter_increase(samples) / span


def irate(samples: Sequence[Sample]) -> float:
    """Per-second rate computed from the last two samples only.

    ``nan`` when fewer than two samples are available or the last two share a
    timestamp.
    """
    if len(samples) < 2:
        return NAN
    previous_ts, previous_value = samples[-2]
    current_ts, current_value = samples[-1]
    span = (current_ts - previous_ts) / NS_PER_SECOND
    if span <= 0.0:
        return NAN
    if current_value >= previous_value:
        increase = current_value - previous_value
    else:
        increase = current_value
    return increase / span


def increase(samples: Sequence[Sample]) -> float:
    """Counter increase over the covered span (``rate * span``).

    This is the *observed* increase; :func:`extrapolated_rate` applies it to a
    full window (that is what the query engine uses for ``increase()``).
    """
    if len(samples) < 2:
        return NAN
    span = _span_seconds(samples)
    if span <= 0.0:
        return NAN
    return rate(samples) * span


def delta(samples: Sequence[Sample]) -> float:
    """Gauge difference between the last and the first sample."""
    if len(samples) < 2:
        return NAN
    return float(samples[-1][1]) - float(samples[0][1])


def deriv(samples: Sequence[Sample]) -> float:
    """Least-squares slope of the samples, in units per second.

    ``nan`` when the regression is undefined (fewer than two points, or all
    timestamps identical).
    """
    if len(samples) < 2:
        return NAN
    origin = samples[0][0]
    xs = [(ts - origin) / NS_PER_SECOND for ts, _ in samples]
    ys = _values(samples)
    count = len(xs)
    mean_x = math.fsum(xs) / count
    mean_y = math.fsum(ys) / count
    denominator = math.fsum((x - mean_x) ** 2 for x in xs)
    if denominator == 0.0:
        return NAN
    numerator = math.fsum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numerator / denominator


# --------------------------------------------------------------------------
# *_over_time family
# --------------------------------------------------------------------------


def sum_over_time(samples: Sequence[Sample]) -> float:
    """Sum of the values; ``0.0`` for an empty input."""
    return math.fsum(_values(samples))


def avg_over_time(samples: Sequence[Sample]) -> float:
    """Arithmetic mean; ``nan`` for an empty input."""
    if not samples:
        return NAN
    return math.fsum(_values(samples)) / len(samples)


def min_over_time(samples: Sequence[Sample]) -> float:
    """Smallest value; ``nan`` for an empty input."""
    if not samples:
        return NAN
    return float(min(value for _, value in samples))


def max_over_time(samples: Sequence[Sample]) -> float:
    """Largest value; ``nan`` for an empty input."""
    if not samples:
        return NAN
    return float(max(value for _, value in samples))


def count_over_time(samples: Sequence[Sample]) -> float:
    """Number of samples, as a float; ``0.0`` for an empty input."""
    return float(len(samples))


def last_over_time(samples: Sequence[Sample]) -> float:
    """Value of the newest sample; ``nan`` for an empty input."""
    if not samples:
        return NAN
    return float(samples[-1][1])


def stddev_over_time(samples: Sequence[Sample]) -> float:
    """Population standard deviation; ``nan`` for an empty input."""
    if not samples:
        return NAN
    return statistics.pstdev(_values(samples))


def quantile_over_time(samples: Sequence[Sample], q: float) -> float:
    """Linear-interpolated quantile *q* in ``[0, 1]``; ``nan`` when empty.

    ``q`` outside ``[0, 1]`` raises :class:`AggregationError`.
    """
    _check_quantile(q)
    if not samples:
        return NAN
    return _quantile_sorted(sorted(_values(samples)), q)


def _check_quantile(q: float) -> None:
    if math.isnan(q) or not (0.0 <= q <= 1.0):
        raise AggregationError("quantile must be between 0 and 1, got %r" % (q,))


def _quantile_sorted(values: Sequence[float], q: float) -> float:
    """Quantile of an already sorted, non-empty list of values (linear)."""
    if len(values) == 1:
        return float(values[0])
    rank = q * (len(values) - 1)
    lower = int(math.floor(rank))
    upper = int(math.ceil(rank))
    if lower == upper:
        return float(values[lower])
    weight = rank - lower
    return float(values[lower]) + (float(values[upper]) - float(values[lower])) * weight


# --------------------------------------------------------------------------
# scalar transforms
# --------------------------------------------------------------------------


def abs_value(v: float) -> float:
    """``|v|``; ``nan`` propagates."""
    return abs(float(v))


def sqrt_value(v: float) -> float:
    """``sqrt(v)``; negative input yields ``nan`` instead of raising."""
    v = float(v)
    if math.isnan(v) or v < 0.0:
        return NAN
    return math.sqrt(v)


def clamp_min_value(v: float, lo: float) -> float:
    """``max(v, lo)`` with ``nan`` propagating from *v*."""
    v = float(v)
    if math.isnan(v):
        return NAN
    return v if v >= lo else float(lo)


def clamp_max_value(v: float, hi: float) -> float:
    """``min(v, hi)`` with ``nan`` propagating from *v*."""
    v = float(v)
    if math.isnan(v):
        return NAN
    return v if v <= hi else float(hi)


# --------------------------------------------------------------------------
# extrapolation
# --------------------------------------------------------------------------


def extrapolated_rate(samples: Sequence[Sample], start: int, end: int) -> float:
    """Counter increase extrapolated onto the window ``[start, end]``.

    Despite the historical name the result is an **increase** in the counter's
    own units, not a per-second rate (``query.py`` uses it for ``increase()``);
    divide it by the window length to get a rate.

    The observed increase is scaled by ``extrapolated / observed``, where the
    head and the tail are each clamped to one average sample interval.  That
    clamp is the whole point: a window that merely clips the first or the last
    chunk must not be inflated across the missing time, because that time was
    never scraped.

    No further upper clamp is needed.  ``(first - start) + (last - first) +
    (end - last)`` is the window exactly, so clamping each side to a smaller
    value can only shorten the extrapolated span; the result therefore never
    exceeds the window, and can never exceed the increase observed inside it
    scaled by ``window / observed``.

    Returns ``nan`` when fewer than two samples are present, the window is
    empty, or the samples share one timestamp.
    """
    if len(samples) < 2:
        return NAN
    window = (end - start) / NS_PER_SECOND
    if window <= 0.0:
        return NAN
    observed = (samples[-1][0] - samples[0][0]) / NS_PER_SECOND
    if observed <= 0.0:
        return NAN
    total_increase = _counter_increase(samples)
    average_interval = observed / (len(samples) - 1)

    head = min(max((samples[0][0] - start) / NS_PER_SECOND, 0.0), average_interval)
    tail = min(max((end - samples[-1][0]) / NS_PER_SECOND, 0.0), average_interval)
    extrapolated = observed + head + tail
    return total_increase * (extrapolated / observed)


# --------------------------------------------------------------------------
# dispatch tables
# --------------------------------------------------------------------------


FUNCTIONS: Dict[str, Callable[..., float]] = {
    "abs": abs_value,
    "sqrt": sqrt_value,
    "clamp_min": clamp_min_value,
    "clamp_max": clamp_max_value,
    "rate": rate,
    "irate": irate,
    "increase": increase,
    "delta": delta,
    "deriv": deriv,
    "sum_over_time": sum_over_time,
    "avg_over_time": avg_over_time,
    "min_over_time": min_over_time,
    "max_over_time": max_over_time,
    "count_over_time": count_over_time,
    "last_over_time": last_over_time,
    "stddev_over_time": stddev_over_time,
    "quantile_over_time": quantile_over_time,
}
"""Public dispatch table: every name ``query.py`` may call."""

RANGE_FUNCTIONS: FrozenSet[str] = frozenset(
    {
        "rate",
        "irate",
        "increase",
        "delta",
        "deriv",
        "sum_over_time",
        "avg_over_time",
        "min_over_time",
        "max_over_time",
        "count_over_time",
        "last_over_time",
        "stddev_over_time",
        "quantile_over_time",
    }
)
"""Names that require a range selector (``x[5m]``) as their argument."""

AGGREGATORS: Dict[str, str] = {
    "sum": "sum",
    "avg": "avg",
    "min": "min",
    "max": "max",
    "count": "count",
    "stddev": "stddev",
    "stddev_pop": "stddev_pop",
    "quantile": "quantile",
}
"""Aggregation name -> implementation key."""


def aggregate(name: str, values: Sequence[float], *, quantile: float | None = None) -> float:
    """Apply the aggregation *name* to *values*.

    ``sum``/``count`` of an empty input are ``0.0``; ``avg``/``min``/``max``/
    ``stddev``/``quantile`` return ``nan`` when there is nothing to look at.
    ``stddev`` and ``stddev_pop`` are both the *population* standard deviation,
    because the values aggregated at one step of a query are the population.
    """
    key = AGGREGATORS.get(name)
    if key is None:
        raise AggregationError("unknown aggregation %r" % (name,))
    if key == "sum":
        return math.fsum(values)
    if key == "count":
        return float(len(values))
    if key == "quantile":
        if quantile is None:
            raise AggregationError("quantile aggregation needs a quantile argument")
        _check_quantile(quantile)
        if not values:
            return NAN
        return _quantile_sorted(sorted(float(v) for v in values), quantile)
    if not values:
        return NAN
    if key == "avg":
        return math.fsum(values) / len(values)
    if key == "min":
        return float(min(values))
    if key == "max":
        return float(max(values))
    if key in ("stddev", "stddev_pop"):
        return statistics.pstdev(values)
    raise AggregationError("unknown aggregation %r" % (name,))
