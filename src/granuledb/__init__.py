"""GranuleDB — a single-file, zero-dependency embedded time-series database.

GranuleDB stores arbitrarily many named series of ``(timestamp, value)`` samples in one
append-only file. Timestamps are signed 64-bit nanoseconds since the Unix epoch and values
are IEEE-754 doubles, compressed with the Gorilla delta-of-delta / XOR scheme. Appends are
crash safe: every record is framed with a CRC-32C, a torn tail is dropped on the next
writable open, and no ``fsync`` is required for logical consistency.

Quick start
-----------
>>> from granuledb import Store
>>> with Store.open("metrics.granule") as store:
...     store.append("http_requests_total", [1_700_000_000_000_000_000], [1.0])
...     store.append("http_requests_total", [1_700_000_001_000_000_000], [2.0])
...     list(store.read("http_requests_total"))
[(1700000000000000000, 1.0), (1700000001000000000, 2.0)]

>>> from granuledb import Query
>>> with Store.open("metrics.granule", readonly=True) as store:
...     Query(store).instant("http_requests_total").series[0].values()
[2.0]
"""

from __future__ import annotations

from .aggregate import (
    AGGREGATORS,
    FUNCTIONS,
    RANGE_FUNCTIONS,
    aggregate,
    avg_over_time,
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
    stddev_over_time,
    sum_over_time,
)
from .errors import (
    AggregationError,
    CorruptionError,
    EncodingError,
    FormatError,
    GranuleError,
    LockError,
    QueryError,
    SchemaError,
    StoreClosedError,
    TimeParseError,
)
from .query import Match, Point, Query, QueryResult, Series, VectorSelector
from .storage import CompactReport, SeriesMeta, Store, StoreStats, VerifyReport

__version__ = "0.1.0"
__format_version__ = 1

__all__ = [
    "__version__",
    "__format_version__",
    # storage
    "Store",
    "SeriesMeta",
    "StoreStats",
    "VerifyReport",
    "CompactReport",
    # query
    "Query",
    "QueryResult",
    "Series",
    "Point",
    "Match",
    "VectorSelector",
    # aggregation
    "aggregate",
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
    "extrapolated_rate",
    "FUNCTIONS",
    "RANGE_FUNCTIONS",
    "AGGREGATORS",
    # errors
    "GranuleError",
    "FormatError",
    "CorruptionError",
    "SchemaError",
    "LockError",
    "StoreClosedError",
    "EncodingError",
    "QueryError",
    "AggregationError",
    "TimeParseError",
]
