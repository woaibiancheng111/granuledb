"""Tests for :mod:`granuledb.gorilla` -- the delta-of-delta / XOR block codec.

The codec is the part of the engine that has to be exactly right: every block on
disk is a bit stream that only this module can read.  The tests therefore pin the
wire format (header size, one code path per delta-of-delta bucket, the 64-bit
width edge case), prove exact float round-tripping through raw bit comparison,
and prove that :func:`decode_block` rejects damage instead of inventing data.
"""

from __future__ import annotations

import random
import struct
from typing import Iterable, List, Sequence, Tuple

import pytest

from granuledb import gorilla
from granuledb.errors import CorruptionError, EncodingError

#: 2023-11-14T22:13:20Z in nanoseconds; a realistic epoch for a time series.
START = 1_700_000_000_000_000_000
SECOND = 1_000_000_000
MILLI = 1_000_000
MINUTE = 60 * SECOND

_F64 = struct.Struct("<d")
_U64 = struct.Struct("<Q")
_HEADER = struct.Struct("<IQQ")


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def bits_of(value: float) -> int:
    """Raw IEEE-754 bits of a float64 (so ``-0.0`` compares differently to ``0.0``)."""
    return _U64.unpack(_F64.pack(value))[0]


def evenly(n: int, *, start: int = START, step: int = 15 * SECOND) -> List[int]:
    """``n`` timestamps spaced by ``step``."""
    return [start + index * step for index in range(n)]


def round_trip(timestamps: Sequence[int], values: Sequence[float]) -> bytes:
    """Encode then decode a block, asserting an exact round trip."""
    encoded = gorilla.encode_block(timestamps, values)
    got_ts, got_values = gorilla.decode_block(encoded)
    assert got_ts == list(timestamps)
    assert [bits_of(v) for v in got_values] == [bits_of(v) for v in values]
    return encoded


def pack_bits(items: Iterable[Tuple[int, int]]) -> bytes:
    """Pack ``(value, width)`` pairs big-endian, zero padded, for hand-made blocks."""
    acc = 0
    nbits = 0
    out = bytearray()
    for value, width in items:
        acc = (acc << width) | (value & ((1 << width) - 1))
        nbits += width
        while nbits >= 8:
            nbits -= 8
            out.append((acc >> nbits) & 0xFF)
            acc &= (1 << nbits) - 1
    if nbits:
        out.append((acc << (8 - nbits)) & 0xFF)
    return bytes(out)


def handmade(
    count: int, first_ts: int, first_value: float, codes: Iterable[Tuple[int, int]]
) -> bytes:
    """Build a block by hand: fixed header plus explicit ``(value, width)`` codes."""
    return _HEADER.pack(count, first_ts, bits_of(first_value)) + pack_bits(codes)


# --------------------------------------------------------------------------------------
# round trips
# --------------------------------------------------------------------------------------


def test_random_walk_round_trip_10k_points() -> None:
    """10k jittered timestamps and a meandering value stream survive unchanged."""
    rng = random.Random(20240211)
    timestamps: List[int] = []
    values: List[float] = []
    stamp = START
    value = 100.0
    for _ in range(10_000):
        stamp += rng.randint(1, 5 * MILLI)
        value += rng.uniform(-2.5, 2.5)
        if rng.random() < 0.15:  # repeats exercise the "xor == 0" fast path
            value = round(value, 3)
        timestamps.append(stamp)
        values.append(value)
    round_trip(timestamps, values)


def test_random_walk_with_repeated_values_round_trips() -> None:
    """A stream with long constant runs exercises the reused significance window."""
    rng = random.Random(7)
    timestamps = evenly(2_000, step=SECOND)
    values: List[float] = []
    for index in range(2_000):
        values.append(3.25 if index % 7 else rng.uniform(-1e6, 1e6))
    round_trip(timestamps, values)


def test_constant_series_compresses_to_two_bits_per_point() -> None:
    """A constant series costs 1 bit per column per point (2 bits/point floor).

    The wire format gives a zero delta-of-delta a single ``0`` bit and an
    unchanged value a single ``0`` bit, so 2.0 bits/point is the theoretical
    floor for this layout; anything above it means a code path is wasting bits.
    """
    count = 10_000
    encoded = round_trip(evenly(count, step=MINUTE), [42.0] * count)

    bits = len(encoded) * 8
    per_point = bits / count
    assert 2.0 <= per_point < 2.1, "constant series took %.3f bits/point" % per_point
    # 128 bits/point would be the uncompressed size: 16 bytes of header + payload.
    assert per_point < 128 / 40


def test_monotonic_millisecond_and_nanosecond_spacing() -> None:
    """Regular ms and ns grids round trip (both are plain delta-of-delta zero runs)."""
    for step in (MILLI, 1):
        timestamps = evenly(500, step=step)
        values = [float(index % 13) for index in range(500)]
        round_trip(timestamps, values)


@pytest.mark.parametrize(
    ("timestamps"),
    [
        [0, 1],  # dod absent, single delta
        [0, 5, 20],  # dod = +10 -> 9-bit bucket
        [0, 100, 130],  # dod = -70 -> 9-bit negative bucket
        [0, 5, 110],  # dod = +100 -> 12-bit bucket
        [0, 5, 110 + 1_500],  # dod = +1500 -> 12-bit bucket upper half
        [0, 1, 2, 3, 3003],  # dod = +2999 -> 36-bit fallback bucket
        [0, 1, 2, 3, 3004],  # dod = +3000 -> 36-bit fallback bucket
        [
            -(1 << 62),
            -(1 << 62) + (1 << 40),
            -(1 << 62) + 2 * (1 << 40),
        ],  # first delta 2**40, then dod 0
        [-(1 << 63), -(1 << 63) + 1, -(1 << 63) + 2],  # extreme negative epoch
        [(1 << 63) - 3, (1 << 63) - 2, (1 << 63) - 1],  # extreme positive epoch
        [0, 2**20, 2**21, 2**21 + 2**20],  # large but legal deltas
        [0, 0x1_0000_0000, 0x2_0000_0000, 0x3_0000_0000],  # delta > 32 bits, dod == 0
    ],
)
def test_timestamp_buckets_round_trip(timestamps: List[int]) -> None:
    """Every delta-of-delta bucket decodes back to the same timestamps."""
    values = [float(index) + 0.5 for index in range(len(timestamps))]
    round_trip(timestamps, values)


@pytest.mark.parametrize(
    ("timestamps", "values"),
    [
        ([START], [1.0]),
        ([0], [0.0]),
        ([-(1 << 63)], [float("-inf") if False else -1.7976931348623157e308]),
        ([(1 << 63) - 1], [5e-324]),  # smallest subnormal
        ([1, 2], [0.0, -0.0]),
        ([1, 2], [1.0, -1.0000000000000002]),  # xor needs the full 64-bit window
        ([1, 2, 3], [0.0, 0.0, 0.0]),
        ([1, 2, 3, 4], [1.0, 2.0, 4.0, 8.0]),  # shifting significance window
    ],
)
def test_value_edge_cases_round_trip_exactly(timestamps: List[int], values: List[float]) -> None:
    """Exact bit patterns survive, including signed zero, subnormals and width 64."""
    round_trip(timestamps, values)


def test_single_point_block_is_header_only() -> None:
    """One point needs exactly the 20-byte header and no bit stream at all."""
    encoded = gorilla.encode_block([START], [2.5])
    assert len(encoded) == gorilla.block_header_size() == 20
    assert gorilla.block_point_count(encoded) == 1
    assert gorilla.decode_block(encoded) == ([START], [2.5])


def test_large_block_round_trip_of_one_value() -> None:
    """A single value repeated 4096 times stays exact and small."""
    count = 4096
    encoded = round_trip(evenly(count, step=SECOND), [-0.125] * count)
    assert len(encoded) < count * 2


# --------------------------------------------------------------------------------------
# encoder validation
# --------------------------------------------------------------------------------------


def test_encode_rejects_length_mismatch() -> None:
    """Different numbers of timestamps and values is a programming error."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([1, 2], [1.0])


def test_encode_rejects_empty_input() -> None:
    """A block with no points cannot be represented (count >= 1)."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([], [])


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_encode_rejects_non_finite_values(value: float) -> None:
    """NaN and infinities are not storable samples."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([START], [value])
    with pytest.raises(EncodingError):
        gorilla.encode_block([START, START + 1], [1.0, value])


@pytest.mark.parametrize("timestamps", [[5, 5], [5, 4], [0, 10, 10]])
def test_encode_rejects_non_increasing_timestamps(timestamps: List[int]) -> None:
    """Timestamps inside a block must strictly increase."""
    with pytest.raises(EncodingError):
        gorilla.encode_block(timestamps, [1.0] * len(timestamps))


@pytest.mark.parametrize("stamp", [True, False, 1.5, "10", None])
def test_encode_rejects_non_integer_timestamps(stamp: object) -> None:
    """Timestamps are int64 nanoseconds; booleans and floats are rejected."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([stamp, 2], [1.0, 2.0])  # type: ignore[list-item]


@pytest.mark.parametrize("stamp", [-(1 << 63) - 1, (1 << 63)])
def test_encode_rejects_out_of_range_timestamps(stamp: int) -> None:
    """Anything outside signed 64-bit nanoseconds is unrepresentable."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([stamp], [1.0])


def test_encode_rejects_delta_that_does_not_fit_int64() -> None:
    """The first delta is raw 64 bits read back signed, so it must fit int64."""
    with pytest.raises(EncodingError):
        gorilla.encode_block([-(1 << 63), (1 << 63) - 1], [1.0, 2.0])


def test_encode_rejects_delta_of_delta_beyond_64_bits() -> None:
    """The widest escape holds a signed 64-bit dod; beyond that is unrepresentable.

    ``I64_MIN, I64_MIN + 1, I64_MAX`` is strictly increasing, so it passes the
    timestamp checks, yet its second delta (and therefore the delta-of-delta)
    leaves the int64 range.  This pins the guard on the ``11111`` bucket.
    """
    with pytest.raises(EncodingError):
        gorilla.encode_block([-(1 << 63), -(1 << 63) + 1, (1 << 63) - 1], [1.0, 2.0, 3.0])


# --------------------------------------------------------------------------------------
# the 64-bit delta-of-delta escape
# --------------------------------------------------------------------------------------


def test_scrape_gap_round_trips() -> None:
    """A 15s scrape grid with one 4-minute gap must encode (real monitoring data)."""
    seconds = [0, 15, 30, 45, 240, 255, 270]
    timestamps = [second * 1_000_000_000 for second in seconds]
    values = [float(index) for index in range(len(seconds))]
    round_trip(timestamps, values)


def test_single_24_hour_gap_round_trips() -> None:
    """One adjacent pair a day apart: the first delta is raw, so this is free."""
    day = 24 * 60 * 60 * 1_000_000_000
    round_trip([0, day], [1.5, 2.5])


def test_dod_just_past_the_32_bit_bucket_round_trips() -> None:
    """A dod of exactly 2**31 must take the 64-bit escape, not be rejected.

    Deltas are 1, 2, then ``2**31 + 2``, so the last delta-of-delta is exactly
    ``2**31`` — one past the ``11110`` bucket's signed 32-bit maximum.
    """
    dod = 1 << 31
    timestamps = [0, 1, 3, 5 + dod]
    assert (timestamps[3] - timestamps[2]) - (timestamps[2] - timestamps[1]) == dod
    round_trip(timestamps, [0.5, 1.5, 2.5, 3.5])


def test_negative_dod_just_past_the_32_bit_bucket_round_trips() -> None:
    """A dod of ``-(2**31) - 1`` must also take the 64-bit escape."""
    step = (1 << 31) + 1
    # Even deltas of ``step + 1``, then one delta smaller by ``step``.
    timestamps = [0, step + 1, 2 * (step + 1), 3 * (step + 1) - step]
    assert (timestamps[3] - timestamps[2]) - (timestamps[2] - timestamps[1]) == -step
    round_trip(timestamps, [0.5, 1.5, 2.5, 3.5])


def test_sparse_series_round_trips_exactly() -> None:
    """A ~15% dense 15s grid round-trips exactly.

    Bits per point are not bounded here on purpose.  Random dropout on a
    nanosecond grid produces mostly new delta-of-deltas, so nearly every
    timestamp takes the 69-bit escape (5 bit prefix + 64 bit payload) and no
    lossless encoder can do better without a dictionary.  What must hold is
    that the data is representable at all and comes back bit-exact; the cost
    of *regular* sparsity is pinned by the test below.
    """
    rng = random.Random(90210)
    timestamps: List[int] = []
    for tick in range(1400):
        if rng.random() < 0.15:
            timestamps.append(tick * 15 * 1_000_000_000)
    values = [round(20.0 + index * 0.001, 3) for index in range(len(timestamps))]
    data = round_trip(timestamps, values)
    assert len(timestamps) >= 180
    # Still far cheaper than storing each timestamp raw at 64 bits plus values.
    assert len(data) * 8 / len(timestamps) < 128.0


def test_regular_grid_with_a_gap_stays_cheap() -> None:
    """A regular grid plus one outage must amortise the 64-bit escape."""
    step = 15 * 1_000_000_000
    grid = [index * step for index in range(500)]
    shifted = grid[:250] + [stamp + 24 * 60 * 60 * 1_000_000_000 for stamp in grid[250:]]
    values = [20.0 + index * 0.001 for index in range(500)]
    with_gap = round_trip(shifted, values)
    no_gap = round_trip(grid, values)
    bits_per_point = len(with_gap) * 8 / len(shifted)
    # Regular dod costs 1 bit and a steady value costs 1 bit, so the block sits
    # near 50 bits/point; one 69-bit escape on 500 points must stay under 60.
    assert bits_per_point < 60.0, bits_per_point
    # The escape is real but rare: it costs about 136 bits in total.
    assert len(with_gap) - len(no_gap) <= 20


def test_truncated_64_bit_escape_is_corruption_not_struct_error() -> None:
    """A torn ``11111`` payload must raise CorruptionError, never struct.error."""
    data = gorilla.encode_block([0, 1, 2, 3, 1 << 40], [1.0, 2.0, 3.0, 4.0, 5.0])
    # Trim the last byte so the final timestamp/value codes run out mid-read.
    for cut in range(len(data) - 1, max(len(data) - 4, gorilla.block_header_size()), -1):
        with pytest.raises(CorruptionError):
            gorilla.decode_block(data[:cut])


def test_hand_written_64_bit_escape_decodes() -> None:
    """A hand-built ``11111`` timestamp code decodes to the intended timestamps.

    This checks the decoder against the wire table rather than against our own
    encoder: prefix ``11111`` followed by a signed 64-bit dod.
    """
    first = 0
    delta = 1
    dod = 1 << 40
    timestamps = [first, first + delta, first + delta + (delta + dod)]
    header = _HEADER.pack(len(timestamps), first, bits_of(1.0))
    codes = [
        (delta, 64),  # first delta, raw
        (0b11111, 5),  # 64-bit escape prefix
        (dod, 64),  # dod payload
        (0, 1),  # value 2: xor == 0
        (0, 1),  # value 3: xor == 0
    ]
    data = header + pack_bits(codes)
    got_ts, got_values = gorilla.decode_block(data)
    assert got_ts == timestamps
    assert got_values == [1.0, 1.0, 1.0]


# --------------------------------------------------------------------------------------
# decoder damage handling
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("data", [b"", b"\x00", b"\x00\x00\x00", b"\x00" * 19])
def test_block_point_count_rejects_short_headers(data: bytes) -> None:
    """A block shorter than its 20-byte header is corrupt, not empty."""
    with pytest.raises(CorruptionError):
        gorilla.block_point_count(data)


@pytest.mark.parametrize("count", [0, gorilla.MAX_POINTS_PER_BLOCK + 1, 0xFFFFFFFF])
def test_block_point_count_rejects_impossible_counts(count: int) -> None:
    """A zero or absurd count is rejected before anything is allocated."""
    data = _HEADER.pack(count, START, bits_of(1.0)) + b"\x00" * 16
    with pytest.raises(CorruptionError):
        gorilla.block_point_count(data)


def test_block_point_count_rejects_non_bytes() -> None:
    """Non-bytes input is a caller error, reported as corruption like the rest."""
    with pytest.raises(CorruptionError):
        gorilla.block_point_count([1, 2, 3])  # type: ignore[arg-type]


def test_decode_rejects_absurd_declared_count() -> None:
    """A count the payload cannot possibly hold is rejected up front."""
    data = _HEADER.pack(1000, START, bits_of(1.0)) + b"\x00" * 4
    with pytest.raises(CorruptionError):
        gorilla.decode_block(data)


def test_decode_rejects_non_increasing_reconstructed_timestamps() -> None:
    """A zero first delta reconstructs a repeated timestamp -- corruption, not data."""
    data = handmade(3, 100, 1.0, [(0, 64), (0, 1), (0, 1), (0, 1)])
    with pytest.raises(CorruptionError) as caught:
        gorilla.decode_block(data)
    assert "increasing" in str(caught.value)


def test_decode_rejects_reused_value_window_before_it_exists() -> None:
    """The first non-zero XOR must define the window; reusing it first is damage."""
    codes = [
        (1, 64),  # first timestamp delta = 1
        (1, 1),  # value XOR is non-zero
        (0, 1),  # "reuse the previous window" -- but there is none yet
    ]
    data = handmade(2, 100, 1.0, codes)
    with pytest.raises(CorruptionError) as caught:
        gorilla.decode_block(data)
    assert "window" in str(caught.value)


def test_decode_rejects_impossible_value_window() -> None:
    """leading + width > 64 cannot describe a float64."""
    codes = [
        (1, 64),  # timestamp delta
        (1, 1),  # value XOR non-zero
        (1, 1),  # new window follows
        (31, 5),  # leading zeros = 31
        (63, 6),  # width code 63 -> width 63, so 31 + 63 > 64
    ]
    data = handmade(2, 100, 1.0, codes)
    with pytest.raises(CorruptionError):
        gorilla.decode_block(data)


def test_decode_rejects_truncated_bit_stream() -> None:
    """Cutting bytes off the end is detected, never silently filled with zeros."""
    timestamps = evenly(5, step=SECOND)
    encoded = gorilla.encode_block(timestamps, [1.0, 2.0, 3.0, 4.0, 5.0])
    for cut in range(1, len(encoded) - gorilla.block_header_size()):
        with pytest.raises(CorruptionError):
            gorilla.decode_block(encoded[: len(encoded) - cut])


def test_decode_rejects_garbage_payload() -> None:
    """Random payload bytes either decode consistently or raise -- never both."""
    rng = random.Random(99)
    for _ in range(200):
        count = rng.randint(2, 8)
        payload = bytes(rng.randrange(256) for _ in range(rng.randint(0, 40)))
        data = _HEADER.pack(count, START, bits_of(1.0)) + payload
        try:
            timestamps, values = gorilla.decode_block(data)
        except CorruptionError:
            continue
        assert len(timestamps) == len(values) == count
        assert all(b > a for a, b in zip(timestamps, timestamps[1:]))


def test_decode_rejects_non_bytes() -> None:
    """The decoder accepts bytes-like objects only."""
    with pytest.raises(CorruptionError):
        gorilla.decode_block("not a block")  # type: ignore[arg-type]
    assert gorilla.decode_block(memoryview(gorilla.encode_block([1], [1.0]))) == (
        [1],
        [1.0],
    )


def test_decode_accepts_bytearray_and_memoryview() -> None:
    """Bytes-like inputs are decoded identically to ``bytes``."""
    encoded = gorilla.encode_block(evenly(10, step=SECOND), [float(i) for i in range(10)])
    expected = gorilla.decode_block(encoded)
    assert gorilla.decode_block(bytearray(encoded)) == expected
    assert gorilla.decode_block(memoryview(encoded)) == expected


# --------------------------------------------------------------------------------------
# encoding efficiency sanity
# --------------------------------------------------------------------------------------


def test_compression_beats_raw_storage_by_a_wide_margin() -> None:
    """A realistic 15s grid with a gradually moving value costs far less than 16 bytes/point.

    Raw storage would be 16 bytes per sample (8 for the timestamp, 8 for the
    value).  A value that changes on every sample still leaves the timestamp
    stream at one bit per point, so this stays comfortably under a quarter of
    the uncompressed size.
    """
    count = 2_000
    timestamps = evenly(count, step=15 * SECOND)
    values = [1000.0 + (index % 100) * 0.25 for index in range(count)]
    encoded = round_trip(timestamps, values)
    per_point_bytes = len(encoded) / count
    assert per_point_bytes < 4.0, "%.3f bytes/point is not compressed" % per_point_bytes
