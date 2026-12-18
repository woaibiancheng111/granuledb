"""Bit-level block codec (Gorilla style) for GranuleDB.

A block is a self-describing byte string::

    u32  count                      >= 1
    u64  first_ts                   raw two's complement i64 bits
    u64  first_value                raw IEEE-754 float64 bits
    <count-1 timestamp delta-of-delta codes>
    <count-1 value XOR codes>
    <zero padding to the next byte boundary>

Timestamps use delta-of-delta with the first delta written raw as 64 bits, so a
block absorbs one arbitrary jump (epoch change, clock skew) without falling back
to 36-bit codes.  Values use XOR against the previous value with a rolling
significance window ``(leading, width)``; the window is reused whenever it still
covers every set bit of the next XOR.

The encoder validates its input aggressively and raises
:class:`~granuledb.errors.EncodingError`.  The decoder never trusts its input: it
raises :class:`~granuledb.errors.CorruptionError` with a byte offset instead of
returning nonsense.
"""

from __future__ import annotations

import struct
from typing import List, Sequence, Tuple

from .errors import CorruptionError, EncodingError

__all__ = [
    "MAX_POINTS_PER_BLOCK",
    "block_header_size",
    "block_point_count",
    "decode_block",
    "encode_block",
]

#: ``u32 count | u64 first_ts | u64 first_value``
_HEADER = struct.Struct("<IQQ")
_HEADER_SIZE = _HEADER.size  # 20

_FLOAT_BITS = struct.Struct("<d")
_UINT64 = struct.Struct("<Q")

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_I64_MASK = (1 << 64) - 1
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1

#: Hard ceiling on the point count a single block may declare.  Anything above
#: this is treated as corruption rather than as a reason to allocate memory.
MAX_POINTS_PER_BLOCK = 1 << 24


# ---------------------------------------------------------------------------
# bit plumbing
# ---------------------------------------------------------------------------


class _BitWriter:
    """Big-endian bit accumulator writing into a ``bytearray``."""

    __slots__ = ("_acc", "_bytes", "_nbits")

    def __init__(self) -> None:
        self._bytes = bytearray()
        self._acc = 0
        self._nbits = 0

    def write(self, value: int, width: int) -> None:
        """Append the low ``width`` bits of ``value`` (two's complement)."""
        if width <= 0:
            return
        self._acc = (self._acc << width) | (value & ((1 << width) - 1))
        self._nbits += width
        while self._nbits >= 8:
            self._nbits -= 8
            self._bytes.append((self._acc >> self._nbits) & 0xFF)
            self._acc &= (1 << self._nbits) - 1

    def bit_length(self) -> int:
        """Number of bits written so far."""
        return len(self._bytes) * 8 + self._nbits

    def finish(self) -> bytes:
        """Flush the final partial byte (zero padded) and return the bytes."""
        if self._nbits:
            self._bytes.append((self._acc << (8 - self._nbits)) & 0xFF)
            self._acc = 0
            self._nbits = 0
        return bytes(self._bytes)


class _BitReader:
    """Big-endian bit reader over immutable bytes with full bounds checks."""

    __slots__ = ("_data", "_limit", "_pos")

    def __init__(self, data: bytes, start_byte: int) -> None:
        self._data = data
        self._pos = start_byte * 8
        self._limit = len(data) * 8

    def bits_left(self) -> int:
        """Bits remaining before the end of the buffer."""
        return self._limit - self._pos

    def byte_offset(self) -> int:
        """Byte offset of the next bit to be read."""
        return self._pos >> 3

    def read(self, width: int, *, what: str = "block") -> int:
        """Read ``width`` bits as an unsigned big-endian integer."""
        if width <= 0:
            return 0
        end = self._pos + width
        if end > self._limit:
            raise CorruptionError(
                "truncated %s: need %d bit(s), only %d available"
                % (what, width, self._limit - self._pos),
                offset=self._pos >> 3,
            )
        first = self._pos >> 3
        last = (end + 7) >> 3
        chunk = int.from_bytes(self._data[first:last], "big")
        shift = (last << 3) - end
        self._pos = end
        return (chunk >> shift) & ((1 << width) - 1)

    def read_signed(self, width: int, *, what: str = "block") -> int:
        """Read ``width`` bits as a big-endian two's complement integer."""
        raw = self.read(width, what=what)
        if raw >> (width - 1):
            return raw - (1 << width)
        return raw


def _float_to_bits(value: float) -> int:
    """Raw IEEE-754 bits of a float64."""
    # ``struct.Struct.unpack`` is typed as ``tuple[Any, ...]``; ``int()`` pins the
    # concrete type instead of letting an ``Any`` escape the function.
    return int(_UINT64.unpack(_FLOAT_BITS.pack(value))[0])


def _bits_to_float(bits: int) -> float:
    """Reinterpret raw 64 bits as a float64."""
    return float(_FLOAT_BITS.unpack(_UINT64.pack(bits & _I64_MASK))[0])


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------


def block_header_size() -> int:
    """Return the number of header bytes every encoded block starts with."""
    return _HEADER_SIZE


def block_point_count(data: bytes) -> int:
    """Return the point count stored in an encoded block header.

    Only the fixed header is inspected, so this is cheap enough to call while
    walking a file.  Raises :class:`CorruptionError` when the header is
    truncated or declares an impossible count.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise CorruptionError("block data must be bytes-like", offset=0)
    if len(data) < _HEADER_SIZE:
        raise CorruptionError(
            "truncated block header: need %d bytes, got %d" % (_HEADER_SIZE, len(data)),
            offset=0,
        )
    count = int(struct.unpack_from("<I", data, 0)[0])
    if count < 1 or count > MAX_POINTS_PER_BLOCK:
        raise CorruptionError("invalid block point count %d" % count, offset=0)
    return count


def encode_block(timestamps: Sequence[int], values: Sequence[float]) -> bytes:
    """Encode one block of ``(timestamp, value)`` pairs.

    Parameters
    ----------
    timestamps:
        Strictly increasing signed 64-bit nanosecond timestamps.
    values:
        Finite float64 values, one per timestamp.

    Returns
    -------
    bytes
        Self-describing block: header, codes, zero padding to a byte boundary.

    Raises
    ------
    EncodingError
        On length mismatch, empty input, non-integer / non-increasing /
        out-of-range timestamps, a non-finite value, a first delta that does not
        fit a signed 64-bit field, or a delta-of-delta beyond 64 bits.
    """
    count = len(timestamps)
    if count != len(values):
        raise EncodingError("timestamp/value length mismatch: %d != %d" % (count, len(values)))
    if count < 1:
        raise EncodingError("cannot encode an empty block")

    normalised: List[int] = []
    previous = None
    for index, ts in enumerate(timestamps):
        if isinstance(ts, bool) or not isinstance(ts, int):
            raise EncodingError("timestamp at index %d must be an int, got %r" % (index, ts))
        if ts < _I64_MIN or ts > _I64_MAX:
            raise EncodingError("timestamp %d out of int64 range" % ts)
        if previous is not None and ts <= previous:
            raise EncodingError(
                "timestamps must be strictly increasing: %d then %d" % (previous, ts)
            )
        normalised.append(ts)
        previous = ts

    floats: List[float] = []
    for index, raw in enumerate(values):
        value = float(raw)
        if value != value or value == float("inf") or value == float("-inf"):
            raise EncodingError("value at index %d is not finite: %r" % (index, value))
        floats.append(value)

    if count > 1:
        _check_delta_of_delta_range(normalised)

    # ``first_ts`` is written as the raw two's complement bit pattern of an i64,
    # so negative epochs (pre-1970, or a plain ``-1`` in a unit test) must be
    # masked into the unsigned field; the decoder flips it back.
    out = bytearray(_HEADER.pack(count, normalised[0] & _I64_MASK, _float_to_bits(floats[0])))
    if count > 1:
        writer = _BitWriter()
        _write_timestamps(writer, normalised)
        _write_values(writer, floats)
        out += writer.finish()
    return bytes(out)


def _check_delta_of_delta_range(timestamps: Sequence[int]) -> None:
    """Reject deltas the wire format cannot represent.

    The first delta is stored raw as 64 bits and decoded back as a *signed*
    value, so it must fit in an int64 even though the timestamps themselves may
    span the whole uint64 bit pattern.  Later deltas-of-delta are representable
    at every width (``11110`` holds 32 bits, ``11111`` holds 64), so they need no
    pre-check here; the encoder falls back to the widest bucket instead.
    """
    previous_delta = timestamps[1] - timestamps[0]
    if previous_delta < _I64_MIN or previous_delta > _I64_MAX:
        raise EncodingError(
            "first timestamp delta %d does not fit a signed 64-bit field" % previous_delta
        )


def _write_timestamps(writer: _BitWriter, timestamps: Sequence[int]) -> None:
    """Append the ``count - 1`` timestamp codes (first delta raw, 64 bits)."""
    delta = timestamps[1] - timestamps[0]
    writer.write(delta, 64)
    previous_delta = delta
    for index in range(2, len(timestamps)):
        delta = timestamps[index] - timestamps[index - 1]
        dod = delta - previous_delta
        previous_delta = delta
        if dod == 0:
            writer.write(0, 1)
        elif -63 <= dod <= 64:
            writer.write(0b10, 2)
            writer.write(dod + 63, 7)
        elif -255 <= dod <= 256:
            writer.write(0b110, 3)
            writer.write(dod + 255, 9)
        elif -2047 <= dod <= 2048:
            writer.write(0b1110, 4)
            writer.write(dod + 2047, 12)
        elif _I32_MIN <= dod <= _I32_MAX:
            writer.write(0b11110, 5)
            writer.write(dod, 32)
        elif _I64_MIN <= dod <= _I64_MAX:
            writer.write(0b11111, 5)
            writer.write(dod, 64)
        else:
            # Reachable: strictly increasing int64 timestamps can still produce
            # a delta-of-delta beyond int64, e.g. I64_MIN, I64_MIN + 1, I64_MAX.
            raise EncodingError("delta-of-delta %d does not fit 64 bits" % dod)


def _write_values(writer: _BitWriter, values: Sequence[float]) -> None:
    """Append the ``count - 1`` value XOR codes after the timestamp codes."""
    bits = _float_to_bits(values[0])
    previous_leading = -1
    previous_trailing = -1
    previous_width = -1
    for index in range(1, len(values)):
        current = _float_to_bits(values[index])
        xor = bits ^ current
        bits = current
        if xor == 0:
            writer.write(0, 1)
            continue
        writer.write(1, 1)
        actual_leading = 64 - xor.bit_length()
        actual_trailing = (xor & -xor).bit_length() - 1
        if (
            previous_leading >= 0
            and actual_leading >= previous_leading
            and actual_trailing >= previous_trailing
        ):
            writer.write(0, 1)
            writer.write(xor >> previous_trailing, previous_width)
            continue
        leading = actual_leading if actual_leading < 32 else 31
        width = 64 - leading - actual_trailing
        writer.write(1, 1)
        writer.write(leading, 5)
        writer.write(0 if width == 64 else width, 6)
        writer.write(xor >> actual_trailing, width)
        previous_leading = leading
        previous_trailing = actual_trailing
        previous_width = width


def decode_block(data: bytes) -> Tuple[List[int], List[float]]:
    """Decode one block produced by :func:`encode_block`.

    Returns ``(timestamps, values)``.  Raises :class:`CorruptionError` when the
    header is truncated or inconsistent, when the bit stream ends early, when a
    timestamp leaves the signed 64-bit range, or when the reconstructed
    timestamps are not strictly increasing.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise CorruptionError("block data must be bytes-like", offset=0)
    raw = bytes(data)
    count = block_point_count(raw)
    first_ts, first_bits = _HEADER.unpack_from(raw, 0)[1:]
    if first_ts > _I64_MAX:  # stored as raw two's complement bits
        first_ts -= 1 << 64
    timestamps = [first_ts]
    values = [_bits_to_float(first_bits)]
    if count == 1:
        return timestamps, values

    # Every extra point costs at least one bit per column, so this is a cheap
    # way to reject an absurd count before allocating anything.
    if 2 * (count - 1) > (len(raw) - _HEADER_SIZE) * 8:
        raise CorruptionError(
            "block declares %d points but holds only %d payload byte(s)"
            % (count, len(raw) - _HEADER_SIZE),
            offset=0,
        )

    reader = _BitReader(raw, _HEADER_SIZE)
    _decode_timestamps(reader, timestamps, count)
    _decode_values(reader, values, count, first_bits)
    return timestamps, values


def _decode_timestamps(reader: _BitReader, out: List[int], count: int) -> None:
    """Reconstruct the timestamp column into ``out`` (seeded with ts[0])."""
    first_ts = out[0]
    delta = reader.read_signed(64, what="first timestamp delta")
    ts = first_ts + delta
    _append_timestamp(out, ts, first_ts, reader)
    for _ in range(2, count):
        if reader.read(1) == 0:
            dod = 0
        elif reader.read(1) == 0:
            dod = reader.read(7, what="timestamp delta-of-delta") - 63
        elif reader.read(1) == 0:
            dod = reader.read(9, what="timestamp delta-of-delta") - 255
        elif reader.read(1) == 0:
            dod = reader.read(12, what="timestamp delta-of-delta") - 2047
        elif reader.read(1) == 0:
            dod = reader.read_signed(32, what="timestamp delta-of-delta")
        else:
            dod = reader.read_signed(64, what="timestamp delta-of-delta")
        delta += dod
        previous = out[-1]
        ts = previous + delta
        _append_timestamp(out, ts, previous, reader)


def _append_timestamp(out: List[int], ts: int, previous: int, reader: _BitReader) -> None:
    """Validate one reconstructed timestamp and append it."""
    if ts < _I64_MIN or ts > _I64_MAX:
        raise CorruptionError("timestamp overflow while decoding", offset=reader.byte_offset())
    if ts <= previous:
        raise CorruptionError("timestamps are not strictly increasing", offset=reader.byte_offset())
    out.append(ts)
    if len(out) > MAX_POINTS_PER_BLOCK:  # pragma: no cover - guarded by count
        raise CorruptionError("block point count overflow", offset=0)


def _decode_values(reader: _BitReader, out: List[float], count: int, first_bits: int) -> None:
    """Reconstruct the value column into ``out`` (seeded with value[0])."""
    bits = first_bits
    leading = -1
    width = -1
    trailing = -1
    for _ in range(1, count):
        if reader.read(1) == 0:
            out.append(_bits_to_float(bits))
            continue
        if reader.read(1) == 0:
            if width < 0:
                raise CorruptionError(
                    "value window reused before it was defined",
                    offset=reader.byte_offset(),
                )
            xor = reader.read(width, what="value bits") << trailing
        else:
            leading = reader.read(5, what="value leading zeros")
            width = reader.read(6, what="value width")
            if width == 0:
                width = 64
            if leading + width > 64:
                raise CorruptionError(
                    "invalid value window: leading %d + width %d > 64" % (leading, width),
                    offset=reader.byte_offset(),
                )
            trailing = 64 - leading - width
            xor = reader.read(width, what="value bits") << trailing
        bits ^= xor
        out.append(_bits_to_float(bits))
