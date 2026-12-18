"""Exception hierarchy for :mod:`granuledb`.

Every error raised by the package derives from :class:`GranuleError`, so callers
can catch one base class.  The hierarchy is intentionally flat and small: the
only nesting that matters semantically is ``CorruptionError`` (a ``FormatError``
with a checksum connotation) and ``AggregationError`` (a ``QueryError``).
"""

from __future__ import annotations

from typing import Optional

__all__ = [
    "AggregationError",
    "CorruptionError",
    "EncodingError",
    "FormatError",
    "GranuleError",
    "LockError",
    "QueryError",
    "SchemaError",
    "StoreClosedError",
    "TimeParseError",
]


class GranuleError(Exception):
    """Base class for every error raised by this package."""


class FormatError(GranuleError):
    """Structural problem while reading or writing the persistent format.

    Parameters
    ----------
    message:
        Human readable description of the problem.
    offset:
        Byte offset inside the file (or buffer) where the problem was found.
        ``None`` when the problem is not tied to a single location.
    """

    def __init__(self, message: str, *, offset: Optional[int] = None) -> None:
        super().__init__(message)
        self.message = message
        self.offset = offset

    def __str__(self) -> str:
        if self.offset is None:
            return self.message
        return "%s (offset %d)" % (self.message, self.offset)

    def __repr__(self) -> str:
        return "%s(%r, offset=%r)" % (type(self).__name__, self.message, self.offset)


class CorruptionError(FormatError):
    """Checksum / structural failure while reading persistent data."""


class SchemaError(GranuleError):
    """Series name or label problem."""


class LockError(GranuleError):
    """The store file is locked by another writer."""


class StoreClosedError(GranuleError):
    """Operation on a closed Store."""


class EncodingError(GranuleError):
    """Input cannot be encoded (NaN, unsorted, mismatched lengths, ...)."""


class QueryError(GranuleError):
    """Malformed selector or expression."""


class AggregationError(QueryError):
    """A function/aggregation used with the wrong arity or argument."""


class TimeParseError(GranuleError):
    """Unparsable timestamp literal."""
