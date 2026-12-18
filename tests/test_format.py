"""Tests for :mod:`granuledb.format` -- the on-disk byte layout.

These tests pin the physical contract: a 64-byte header whose CRC covers only
its first 12 bytes, a 14-byte record frame, and payload codecs whose field
offsets are fixed.  They also pin the recovery primitive, because that is what
decides how much of a crash-damaged file survives: hand :func:`scan_records`
in anything and it reports a problem instead of raising.
"""

from __future__ import annotations

import struct
from typing import List, Tuple

import pytest

from granuledb import format as fmt
from granuledb.errors import FormatError
from granuledb.format import (
    COMMIT_PAYLOAD_SIZE,
    DELETE_PAYLOAD_SIZE,
    FILE_HEADER_SIZE,
    FORMAT_VERSION,
    HEADER_CRC_OFFSET,
    HEADER_CREATED_OFFSET,
    HEADER_FLAGS_OFFSET,
    HEADER_MAGIC_OFFSET,
    HEADER_VERSION_OFFSET,
    INFINITE_NS,
    MAGIC,
    MAX_PAYLOAD_LEN,
    RECORD_FLAG_CLEAN_SHUTDOWN,
    RECORD_HEADER_SIZE,
    RECORD_MAGIC,
    SCHEMA_PAYLOAD_SIZE,
    RecordType,
    crc32c,
    iter_records,
    pack_block_payload,
    pack_commit_payload,
    pack_delete_payload,
    pack_header,
    pack_record,
    pack_schema_payload,
    pack_series_payload,
    record_total_len,
    scan_from,
    scan_records,
    unpack_block_payload,
    unpack_commit_payload,
    unpack_delete_payload,
    unpack_header,
    unpack_schema_payload,
    unpack_series_payload,
)

CREATED = 1_700_000_000_000_000_000
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def header_with(**fields: int) -> bytes:
    """Build a header, letting a test override any single field."""
    kwargs = {"created_ns": CREATED, "flags": 0, "record_count_hint": 0}
    kwargs.update(fields)
    return pack_header(**kwargs)


def single_record_file(rec_type: int, payload: bytes) -> Tuple[bytes, int]:
    """A header plus one record; returns the buffer and the record offset."""
    return header_with() + pack_record(rec_type, payload), FILE_HEADER_SIZE


# --------------------------------------------------------------------------------------
# crc32c
# --------------------------------------------------------------------------------------


def test_crc32c_reference_vector() -> None:
    """The Castagnoli check value for ``123456789`` is 0xE3069283."""
    assert crc32c(b"123456789") == 0xE3069283


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", 0x00000000),
        (b"\x00", 0x527D5351),
        (b"a", 0xC1D04330),
        (b"123456789", 0xE3069283),
    ],
)
def test_crc32c_known_values(payload: bytes, expected: int) -> None:
    """A handful of independently known CRC-32C values."""
    assert crc32c(payload) == expected


def reference_crc32c(data: bytes) -> int:
    """Bit-at-a-time CRC-32C with no lookup table, written straight from the spec.

    A second, structurally different implementation: if the table in
    :mod:`granuledb.format` were built from the wrong polynomial, this would
    disagree on essentially every input.
    """
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x82F63B78 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


def test_crc32c_matches_an_independent_bitwise_implementation() -> None:
    """The table-driven checksum agrees with a spec-literal bitwise one."""
    import random

    rng = random.Random(31337)
    samples = [bytes(rng.randrange(256) for _ in range(rng.randint(0, 256))) for _ in range(120)]
    samples += [b"\x00" * length for length in range(0, 40)]
    samples += [b"\xff" * length for length in range(0, 40)]
    for sample in samples:
        assert crc32c(sample) == reference_crc32c(sample)


def test_crc32c_accepts_bytes_like_and_ignores_type() -> None:
    """``bytes``, ``bytearray`` and ``memoryview`` of the same data agree."""
    data = b"granuledb"
    expected = crc32c(data)
    assert crc32c(bytearray(data)) == expected
    assert crc32c(memoryview(data)) == expected


def test_crc32c_is_sensitive_to_every_bit() -> None:
    """Flipping any single bit of a 64-byte payload changes the checksum."""
    data = bytearray(64)
    baseline = crc32c(bytes(data))
    for index in range(0, 512, 37):  # a sample rather than all 512 positions
        probe = bytearray(data)
        probe[index // 8] ^= 1 << (index % 8)
        assert crc32c(bytes(probe)) != baseline


def test_crc32c_rejects_non_bytes() -> None:
    """The checksum needs a bytes-like object."""
    with pytest.raises(TypeError):
        crc32c("text")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        crc32c([1, 2, 3])  # type: ignore[arg-type]


def test_crc32c_returns_int_in_32_bit_range() -> None:
    """Results are unsigned 32-bit, never negative."""
    for length in range(0, 40):
        value = crc32c(b"\xab" * length)
        assert isinstance(value, int)
        assert 0 <= value <= 0xFFFFFFFF


# --------------------------------------------------------------------------------------
# header
# --------------------------------------------------------------------------------------


def test_pack_header_is_exactly_64_bytes() -> None:
    """The header has a fixed size; every offset below depends on it."""
    assert len(header_with()) == FILE_HEADER_SIZE == 64


def test_pack_header_field_offsets() -> None:
    """Magic, version, flags, CRC, created and hint sit at their contract offsets."""
    data = pack_header(created_ns=CREATED, flags=RECORD_FLAG_CLEAN_SHUTDOWN, record_count_hint=42)

    assert data[:10] == MAGIC
    assert data[HEADER_MAGIC_OFFSET : HEADER_MAGIC_OFFSET + 10] == b"GRANULEDB\x00"
    assert data[HEADER_VERSION_OFFSET] == FORMAT_VERSION
    assert data[HEADER_FLAGS_OFFSET] == 1
    stored_crc = struct.unpack_from("<I", data, HEADER_CRC_OFFSET)[0]
    assert stored_crc == crc32c(data[:HEADER_CRC_OFFSET])
    created, hint, reserved = struct.unpack_from("<qQQ", data, HEADER_CREATED_OFFSET)
    assert (created, hint, reserved) == (CREATED, 42, 0)


def test_header_crc_covers_only_the_first_twelve_bytes() -> None:
    """The CRC field itself and everything after it are outside the checksum."""
    data = bytearray(header_with())
    stored = struct.unpack_from("<I", data, HEADER_CRC_OFFSET)[0]
    assert stored == crc32c(bytes(data[:12]))
    # Changing the created timestamp alone must not invalidate the header CRC;
    # unpack_header re-checks the CRC first, so this parses as a different time.
    struct.pack_into("<q", data, HEADER_CREATED_OFFSET, CREATED + 1)
    reparsed = unpack_header(bytes(data))
    assert reparsed.created_ns == CREATED + 1


def test_header_reserved_region_is_zero() -> None:
    """Bytes 32..63 are reserved and must be zero so the file is reproducible."""
    data = header_with()
    assert data[32:] == b"\x00" * 32


def test_unpack_header_round_trips_every_field() -> None:
    """A packed header parses back to the same ``FileHeader``."""
    for flags in (0, RECORD_FLAG_CLEAN_SHUTDOWN, 0xFF):
        for hint in (0, 1, 1 << 40, (1 << 64) - 1):
            for created in (0, -1, I64_MIN, I64_MAX, CREATED):
                parsed = unpack_header(
                    pack_header(created_ns=created, flags=flags, record_count_hint=hint)
                )
                assert parsed.format_version == FORMAT_VERSION
                assert parsed.flags == flags
                assert parsed.created_ns == created
                assert parsed.record_count_hint == hint


def test_file_header_clean_shutdown_flag() -> None:
    """Bit 0 of ``flags`` is the clean-shutdown marker."""
    assert unpack_header(header_with(flags=0)).clean_shutdown is False
    assert unpack_header(header_with(flags=RECORD_FLAG_CLEAN_SHUTDOWN)).clean_shutdown is True
    # Other flag bits do not set it.
    assert unpack_header(header_with(flags=0xFE)).clean_shutdown is False


def test_file_header_to_dict() -> None:
    """``to_dict`` is JSON-safe and mirrors the parsed fields."""
    parsed = unpack_header(pack_header(created_ns=CREATED, flags=1, record_count_hint=7))
    assert parsed.to_dict() == {
        "format_version": FORMAT_VERSION,
        "flags": 1,
        "created_ns": CREATED,
        "record_count_hint": 7,
        "clean_shutdown": True,
    }


def test_pack_header_rejects_out_of_range_fields() -> None:
    """Each header field has a slot; values that do not fit are rejected."""
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, format_version=256)
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, format_version=-1)
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, flags=256)
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, flags=-1)
    with pytest.raises(FormatError):
        pack_header(created_ns=I64_MIN - 1)
    with pytest.raises(FormatError):
        pack_header(created_ns=I64_MAX + 1)
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, record_count_hint=-1)
    with pytest.raises(FormatError):
        pack_header(created_ns=CREATED, record_count_hint=1 << 64)


@pytest.mark.parametrize("length", [0, 1, 10, 13, 63])
def test_unpack_header_rejects_short_buffers(length: int) -> None:
    """A buffer shorter than the header is a truncated header, with an offset."""
    with pytest.raises(FormatError) as caught:
        unpack_header(b"\x00" * length)
    assert caught.value.offset == length
    assert "truncated" in caught.value.message


def test_unpack_header_rejects_bad_magic() -> None:
    """Anything that is not a GranuleDB file fails at offset 0."""
    bogus = bytearray(header_with())
    bogus[0:10] = b"NOTAGRANUL\x00"
    with pytest.raises(FormatError) as caught:
        unpack_header(bytes(bogus))
    assert caught.value.offset == 0
    assert "magic" in caught.value.message


def test_unpack_header_rejects_corrupt_crc() -> None:
    """A flipped bit in the magic-adjacent region is caught by the CRC."""
    damaged = bytearray(header_with())
    damaged[HEADER_FLAGS_OFFSET] ^= 0x80
    with pytest.raises(FormatError) as caught:
        unpack_header(bytes(damaged))
    assert caught.value.offset == HEADER_CRC_OFFSET
    assert "checksum" in caught.value.message


def test_unpack_header_rejects_unsupported_version() -> None:
    """A newer format version is refused, and the CRC is fixed up first."""
    versioned = bytearray(header_with())
    versioned[HEADER_VERSION_OFFSET] = FORMAT_VERSION + 1
    struct.pack_into("<I", versioned, HEADER_CRC_OFFSET, crc32c(bytes(versioned)[:12]))
    with pytest.raises(FormatError) as caught:
        unpack_header(bytes(versioned))
    assert caught.value.offset == HEADER_VERSION_OFFSET
    assert "version" in caught.value.message


def test_unpack_header_accepts_bytes_like() -> None:
    """A ``bytearray``/``memoryview`` header parses the same as ``bytes``."""
    data = header_with()
    expected = unpack_header(data)
    assert unpack_header(bytearray(data)) == expected
    assert unpack_header(memoryview(data)) == expected


def test_unpack_header_rejects_non_bytes() -> None:
    """A str or list is not a header."""
    with pytest.raises(FormatError):
        unpack_header("GRANULEDB")  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# record framing
# --------------------------------------------------------------------------------------


def test_record_header_is_fourteen_bytes() -> None:
    """magic 4 + type 1 + flags 1 + length 4 + crc 4 = 14."""
    assert RECORD_HEADER_SIZE == 14
    assert RECORD_MAGIC == b"RECD"
    assert record_total_len(0) == RECORD_HEADER_SIZE
    assert record_total_len(100) == RECORD_HEADER_SIZE + 100


def test_record_total_len_rejects_negative() -> None:
    """A negative payload length has no framing."""
    with pytest.raises(FormatError):
        record_total_len(-1)


def test_pack_record_layout() -> None:
    """The frame header carries magic, type, zero flags, length and payload CRC."""
    payload = b"hello granule"
    raw = pack_record(RecordType.SERIES, payload)
    assert raw[:4] == RECORD_MAGIC
    magic, rec_type, flags, length, crc = struct.unpack("<4sBBII", raw[:14])
    assert magic == RECORD_MAGIC
    assert rec_type == int(RecordType.SERIES)
    assert flags == 0
    assert length == len(payload)
    assert crc == crc32c(payload)
    assert raw[14:] == payload
    assert len(raw) == record_total_len(len(payload))


@pytest.mark.parametrize("member", list(RecordType))
def test_record_round_trip_for_every_type(member: RecordType) -> None:
    """Every record type survives a pack/walk cycle with its payload intact."""
    payload = b"\x01\x02\x03\x04" * (int(member) + 1)
    records, end, problems = scan_records(header_with() + pack_record(member, payload))
    assert problems == []
    assert end == FILE_HEADER_SIZE + record_total_len(len(payload))
    assert len(records) == 1
    assert records[0].rec_type == int(member)
    assert records[0].offset == FILE_HEADER_SIZE
    assert bytes(records[0].payload) == payload
    assert records[0].payload_len == len(payload)


def test_pack_record_rejects_unknown_type() -> None:
    """Type tags are a closed set."""
    with pytest.raises(FormatError):
        pack_record(0, b"")
    with pytest.raises(FormatError):
        pack_record(6, b"")
    with pytest.raises(FormatError):
        pack_record(-1, b"")


def test_pack_record_rejects_oversized_payload() -> None:
    """A payload beyond the format limit cannot be framed."""
    with pytest.raises(FormatError) as caught:
        pack_record(RecordType.COMMIT, b"\x00" * (MAX_PAYLOAD_LEN + 1))
    assert "limit" in caught.value.message


def test_pack_record_accepts_empty_payload() -> None:
    """An empty payload is legitimate; the frame is just the header."""
    raw = pack_record(RecordType.COMMIT, b"")
    assert len(raw) == RECORD_HEADER_SIZE
    records, end, problems = scan_records(header_with() + raw)
    assert problems == []
    assert end == FILE_HEADER_SIZE + RECORD_HEADER_SIZE
    assert records[0].payload_len == 0


# --------------------------------------------------------------------------------------
# iter_records
# --------------------------------------------------------------------------------------


def test_iter_records_yields_in_order_and_stops_at_damage() -> None:
    """The iterator walks intact records and quietly stops at the first bad one."""
    good = pack_series_payload(1, "cpu")
    buffer = (
        header_with()
        + pack_record(RecordType.SCHEMA, pack_schema_payload(block_points=1024))
        + pack_record(RecordType.SERIES, good)
        + b"junkjunkjunkjunkjunk"
    )
    found = [record.rec_type for record in iter_records(buffer)]
    assert found == [int(RecordType.SCHEMA), int(RecordType.SERIES)]
    assert [record.offset for record in iter_records(buffer)] == [
        FILE_HEADER_SIZE,
        FILE_HEADER_SIZE + record_total_len(SCHEMA_PAYLOAD_SIZE),
    ]


def test_iter_records_with_explicit_start() -> None:
    """``start`` lets a caller skip the header (or anything else)."""
    raw = pack_record(RecordType.COMMIT, pack_commit_payload(1, 1, 100))
    assert [r.rec_type for r in iter_records(raw, start=0)] == [int(RecordType.COMMIT)]
    assert list(iter_records(raw)) == []


# --------------------------------------------------------------------------------------
# scan_records / scan_from
# --------------------------------------------------------------------------------------


def test_scan_records_reports_empty_record_area_as_clean() -> None:
    """A header with no records is complete, not damaged."""
    records, end, problems = scan_records(header_with())
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert problems == []


@pytest.mark.parametrize("length", [0, 1, 8, 63])
def test_scan_records_reports_a_truncated_header(length: int) -> None:
    """Shorter than the header: no records, a problem, and no exception."""
    records, end, problems = scan_records(b"\x00" * length)
    assert records == []
    assert end == min(length, FILE_HEADER_SIZE)
    assert len(problems) == 1
    assert "header truncated" in problems[0]


def test_scan_records_accepts_a_truncated_file_with_a_valid_header() -> None:
    """The header alone parses even when the file stops right after it."""
    records, end, problems = scan_records(header_with()[:FILE_HEADER_SIZE])
    assert (records, end, problems) == ([], FILE_HEADER_SIZE, [])


def test_scan_records_reports_a_truncated_record_header() -> None:
    """A partial frame header at the tail is the torn-write case."""
    buffer = header_with() + b"RE"
    records, end, problems = scan_records(buffer)
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert len(problems) == 1
    assert "truncated record header" in problems[0]


def test_scan_records_reports_bad_magic() -> None:
    """A magic mismatch means the write never landed; the tail is dropped."""
    buffer = header_with() + b"XXXX" + b"\x00" * 20
    records, end, problems = scan_records(buffer)
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert "bad record magic" in problems[0]


def test_scan_records_reports_unknown_type() -> None:
    """An unrecognised type tag stops the walk with a diagnostic."""
    buffer = header_with() + struct.pack("<4sBBII", b"RECD", 200, 0, 0, 0)
    records, end, problems = scan_records(buffer)
    assert records == []
    assert "unknown record type 200" in problems[0]


def test_scan_records_reports_unexpected_flags() -> None:
    """Non-zero record flags are recorded as a problem but the record still loads."""
    payload = pack_commit_payload(1, 1, FILE_HEADER_SIZE + RECORD_HEADER_SIZE + COMMIT_PAYLOAD_SIZE)
    framed = bytearray(pack_record(RecordType.COMMIT, payload))
    framed[5] = 0x80
    records, end, problems = scan_records(header_with() + bytes(framed))
    assert len(records) == 1
    assert end == FILE_HEADER_SIZE + len(framed)
    assert len(problems) == 1
    assert "unexpected flags" in problems[0]


def test_scan_records_reports_implausible_payload_length() -> None:
    """A length beyond the format limit is refused before any allocation."""
    buffer = header_with() + struct.pack("<4sBBII", b"RECD", 3, 0, MAX_PAYLOAD_LEN + 1, 0)
    records, end, problems = scan_records(buffer)
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert "implausible payload length" in problems[0]


def test_scan_records_reports_a_truncated_payload() -> None:
    """A record cut inside its payload gives up its declared length."""
    payload = pack_series_payload(1, "a-long-series-name")
    buffer = header_with() + pack_record(RecordType.SERIES, payload)
    records, end, problems = scan_records(buffer[:-4])
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert "truncated record" in problems[0]
    assert str(len(payload)) in problems[0]


def test_scan_records_reports_a_checksum_mismatch() -> None:
    """Flipping one payload bit invalidates the record, not the whole file."""
    payload = pack_commit_payload(9, 9, 999)
    framed = bytearray(pack_record(RecordType.COMMIT, payload))
    framed[-1] ^= 0xFF
    records, end, problems = scan_records(header_with() + bytes(framed))
    assert records == []
    assert end == FILE_HEADER_SIZE
    assert "checksum mismatch" in problems[0]


def test_scan_records_keeps_everything_before_the_damage() -> None:
    """Recovery truncates to the last good record, so earlier records survive."""
    good = [
        pack_record(RecordType.SCHEMA, pack_schema_payload(block_points=1024)),
        pack_record(RecordType.SERIES, pack_series_payload(1, "cpu")),
        pack_record(RecordType.SERIES, pack_series_payload(2, "mem")),
    ]
    buffer = header_with() + b"".join(good) + pack_record(RecordType.COMMIT, b"\x00" * 24)[:20]
    records, end, problems = scan_records(buffer)
    assert [r.rec_type for r in records] == [1, 2, 2]
    assert end == FILE_HEADER_SIZE + sum(len(part) for part in good)
    assert len(problems) == 1


def test_scan_records_never_raises_on_arbitrary_bytes() -> None:
    """The recovery primitive is total: any buffer yields a triple."""
    import random

    rng = random.Random(4242)
    for _ in range(300):
        length = rng.randint(0, 200)
        blob = bytes(rng.randrange(256) for _ in range(length))
        records, end, problems = scan_records(blob)
        assert isinstance(records, list)
        assert 0 <= end <= max(length, FILE_HEADER_SIZE)
        assert all(isinstance(problem, str) for problem in problems)
        for record in records:
            assert FILE_HEADER_SIZE <= record.offset < length


def test_scan_from_defaults_to_the_header_size() -> None:
    """``scan_from`` is ``scan_records`` minus the header length check."""
    buffer = header_with() + pack_record(RecordType.SERIES, pack_series_payload(1, "cpu"))
    assert scan_from(buffer) == scan_records(buffer)


def test_scan_from_rejects_a_start_outside_the_buffer() -> None:
    """A start past the end is reported, not raised."""
    buffer = header_with()
    for start in (-1, len(buffer) + 1):
        records, end, problems = scan_from(buffer, start=start)
        assert records == []
        assert "scan start" in problems[0]
    assert scan_from(buffer, start=len(buffer)) == ([], len(buffer), [])


def test_scan_from_reports_offsets_relative_to_the_slice() -> None:
    """A sliced buffer reports offsets from 0, so the caller adds its own base."""
    first = pack_record(RecordType.SERIES, pack_series_payload(1, "cpu"))
    second = pack_record(RecordType.SERIES, pack_series_payload(2, "mem"))
    records, end, problems = scan_from(first + second, start=0)
    assert problems == []
    assert [record.offset for record in records] == [0, len(first)]
    assert end == len(first) + len(second)


# --------------------------------------------------------------------------------------
# payload codecs
# --------------------------------------------------------------------------------------


def test_schema_payload_round_trip() -> None:
    """SCHEMA carries the schema version and the block size."""
    payload = pack_schema_payload(block_points=1024)
    assert len(payload) == SCHEMA_PAYLOAD_SIZE == 8
    assert struct.unpack("<IHH", payload) == (fmt.SCHEMA_VERSION, 1024, 0)
    assert unpack_schema_payload(payload) == (fmt.SCHEMA_VERSION, 1024)


@pytest.mark.parametrize("block_points", [0, -1, 0x10000])
def test_schema_payload_rejects_bad_block_points(block_points: int) -> None:
    """``block_points`` must fit the u16 slot and be at least one."""
    with pytest.raises(FormatError):
        pack_schema_payload(block_points=block_points)


def test_schema_payload_rejects_unknown_version() -> None:
    """Only the current schema version is writable."""
    with pytest.raises(FormatError):
        pack_schema_payload(block_points=1024, schema_version=2)


@pytest.mark.parametrize("length", [0, 4, 7, 9, 12])
def test_unpack_schema_payload_rejects_wrong_length(length: int) -> None:
    """The payload has exactly one legal size."""
    with pytest.raises(FormatError):
        unpack_schema_payload(b"\x00" * length)


def test_unpack_schema_payload_rejects_unknown_version() -> None:
    """A schema version this build cannot read is refused."""
    with pytest.raises(FormatError):
        unpack_schema_payload(struct.pack("<IHH", 99, 1024, 0))


def test_series_payload_round_trip() -> None:
    """SERIES carries the binding id and the canonical name."""
    payload = pack_series_payload(7, 'cpu{host="a"}')
    assert len(payload) == 16 + len('cpu{host="a"}') == 29
    assert struct.unpack_from("<QHB5s", payload, 0) == (7, 13, 0, b"\x00" * 5)
    assert unpack_series_payload(payload) == (7, 'cpu{host="a"}', 0)


def test_series_payload_round_trips_non_ascii_names() -> None:
    """Names are UTF-8; byte length, not character count, is what is stored."""
    name = '温度{城市="北京"}'
    payload = pack_series_payload(1, name)
    encoded_len = struct.unpack_from("<H", payload, 8)[0]
    assert encoded_len == len(name.encode("utf-8"))
    assert unpack_series_payload(payload) == (1, name, 0)


def test_series_payload_rejects_oversized_and_invalid_fields() -> None:
    """Name length, id and flags all have fixed slots."""
    with pytest.raises(FormatError):
        pack_series_payload(1, "x" * (fmt.MAX_NAME_LEN + 1))
    with pytest.raises(FormatError):
        pack_series_payload(1 << 64, "cpu")
    with pytest.raises(FormatError):
        pack_series_payload(-1, "cpu")
    with pytest.raises(FormatError):
        pack_series_payload(1, "cpu", flags=256)


def test_unpack_series_payload_rejects_damaged_payloads() -> None:
    """Truncation, declared/actual length disagreement and bad UTF-8 all fail."""
    with pytest.raises(FormatError):
        unpack_series_payload(b"\x00" * 15)
    good = pack_series_payload(1, "cpu")
    with pytest.raises(FormatError):
        unpack_series_payload(good + b"extra")
    with pytest.raises(FormatError):
        unpack_series_payload(good[:-1])
    # Declared name length beyond the limit.
    with pytest.raises(FormatError):
        unpack_series_payload(struct.pack("<QHB5s", 1, fmt.MAX_NAME_LEN + 1, 0, b"\x00" * 5))
    # Invalid UTF-8 in the name.
    invalid = struct.pack("<QHB5s", 1, 2, 0, b"\x00" * 5) + b"\xff\xfe"
    with pytest.raises(FormatError):
        unpack_series_payload(invalid)


def test_block_payload_round_trip() -> None:
    """BLOCK stores the id, bounds, point count and the encoded bit stream."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([100, 200, 300], [1.5, 2.5, 3.5])
    payload = pack_block_payload(3, 100, 300, encoded)
    assert len(payload) == 32 + len(encoded)
    series_id, min_ts, max_ts, count, stored = unpack_block_payload(payload)
    assert (series_id, min_ts, max_ts, count) == (3, 100, 300, 3)
    assert bytes(stored) == encoded


def test_block_payload_count_comes_from_the_encoded_header() -> None:
    """The declared count can never disagree with the bit stream."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([1, 2, 3, 4, 5], [0.0, 1.0, 2.0, 3.0, 4.0])
    payload = pack_block_payload(1, 1, 5, encoded)
    assert struct.unpack_from("<I", payload, 24)[0] == 5


def test_block_payload_rejects_bad_bounds_and_oversized_body() -> None:
    """Bounds must be ordered int64s and the body must fit the payload limit."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([1], [1.0])
    with pytest.raises(FormatError):
        pack_block_payload(1, 200, 100, encoded)  # min after max
    with pytest.raises(FormatError):
        pack_block_payload(1, I64_MIN - 1, 0, encoded)
    with pytest.raises(FormatError):
        pack_block_payload(1, 0, I64_MAX + 1, encoded)


def test_unpack_block_payload_rejects_damaged_payloads() -> None:
    """Truncation, length disagreement, a zero count and inverted bounds fail."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([1, 2], [1.0, 2.0])
    good = pack_block_payload(1, 1, 2, encoded)
    with pytest.raises(FormatError):
        unpack_block_payload(b"\x00" * 31)
    with pytest.raises(FormatError):
        unpack_block_payload(good + b"tail")
    with pytest.raises(FormatError):
        unpack_block_payload(good[:-1])
    with pytest.raises(FormatError):
        unpack_block_payload(struct.pack("<QqqII", 1, 1, 2, 0, len(encoded)) + encoded)
    with pytest.raises(FormatError):
        unpack_block_payload(struct.pack("<QqqII", 1, 5, 2, 2, len(encoded)) + encoded)


def test_delete_payload_round_trip() -> None:
    """DELETE records a half-open interval and how many points it hid."""
    payload = pack_delete_payload(5, 100, 200, 3)
    assert len(payload) == DELETE_PAYLOAD_SIZE == 32
    assert unpack_delete_payload(payload) == (5, 100, 200, 3)


def test_delete_payload_supports_the_infinity_sentinel() -> None:
    """``end_ns == INFINITE_NS`` is the "delete to the end" spelling."""
    assert INFINITE_NS == I64_MAX
    payload = pack_delete_payload(5, 100, INFINITE_NS, 0)
    assert unpack_delete_payload(payload) == (5, 100, INFINITE_NS, 0)


def test_delete_payload_rejects_out_of_range_fields() -> None:
    """Bounds and the point counter have fixed slots."""
    with pytest.raises(FormatError):
        pack_delete_payload(1, I64_MIN - 1, 0, 0)
    with pytest.raises(FormatError):
        pack_delete_payload(1, 0, I64_MAX + 1, 0)
    with pytest.raises(FormatError):
        pack_delete_payload(1, 0, 0, -1)
    with pytest.raises(FormatError):
        pack_delete_payload(1, 0, 0, 1 << 64)


@pytest.mark.parametrize("length", [0, 31, 33, 64])
def test_unpack_delete_payload_rejects_wrong_length(length: int) -> None:
    """The payload has exactly one legal size."""
    with pytest.raises(FormatError):
        unpack_delete_payload(b"\x00" * length)


def test_commit_payload_round_trip() -> None:
    """COMMIT records the sequence number, the record count and the end offset."""
    payload = pack_commit_payload(4, 100, 8192)
    assert len(payload) == COMMIT_PAYLOAD_SIZE == 24
    assert unpack_commit_payload(payload) == (4, 100, 8192)


def test_commit_payload_rejects_out_of_range_fields() -> None:
    """All three fields are unsigned 64-bit."""
    for bad in (
        {"record_seq": -1},
        {"record_seq": 1 << 64},
        {"record_count": -1},
        {"end_offset": 1 << 64},
    ):
        kwargs = {"record_seq": 1, "record_count": 1, "end_offset": 64}
        kwargs.update(bad)
        with pytest.raises(FormatError):
            pack_commit_payload(**kwargs)


@pytest.mark.parametrize("length", [0, 23, 25, 48])
def test_unpack_commit_payload_rejects_wrong_length(length: int) -> None:
    """The payload has exactly one legal size."""
    with pytest.raises(FormatError):
        unpack_commit_payload(b"\x00" * length)


# --------------------------------------------------------------------------------------
# a whole small file
# --------------------------------------------------------------------------------------


def test_a_complete_file_walks_end_to_end() -> None:
    """A realistic header + SCHEMA + SERIES + BLOCK + COMMIT file parses cleanly."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([10, 20, 30], [1.0, 2.0, 3.0])
    frames: List[bytes] = [
        pack_record(RecordType.SCHEMA, pack_schema_payload(block_points=1024)),
        pack_record(RecordType.SERIES, pack_series_payload(1, 'cpu{host="a"}')),
        pack_record(RecordType.BLOCK, pack_block_payload(1, 10, 30, encoded)),
        pack_record(RecordType.DELETE, pack_delete_payload(1, 20, INFINITE_NS, 2)),
    ]
    ending = FILE_HEADER_SIZE + sum(len(frame) for frame in frames)
    frames.append(pack_record(RecordType.COMMIT, pack_commit_payload(1, len(frames) + 1, ending)))
    buffer = header_with(flags=RECORD_FLAG_CLEAN_SHUTDOWN) + b"".join(frames)

    records, end, problems = scan_records(buffer)
    assert problems == []
    assert end == ending + record_total_len(COMMIT_PAYLOAD_SIZE) == len(buffer)
    assert [record.rec_type for record in records] == [1, 2, 3, 4, 5]

    header = unpack_header(buffer)
    assert header.clean_shutdown is True
    assert unpack_schema_payload(records[0].payload) == (fmt.SCHEMA_VERSION, 1024)
    assert unpack_series_payload(records[1].payload) == (1, 'cpu{host="a"}', 0)
    series_id, min_ts, max_ts, count, body = unpack_block_payload(records[2].payload)
    assert (series_id, min_ts, max_ts, count) == (1, 10, 30, 3)
    assert gorilla.decode_block(bytes(body)) == ([10, 20, 30], [1.0, 2.0, 3.0])
    assert unpack_delete_payload(records[3].payload) == (1, 20, INFINITE_NS, 2)
    assert unpack_commit_payload(records[4].payload) == (1, 5, ending)


def test_record_offsets_match_the_committed_end_offset() -> None:
    """The COMMIT end offset equals the byte after the COMMIT record itself."""
    frames = [
        pack_record(RecordType.SCHEMA, pack_schema_payload(block_points=64)),
        pack_record(RecordType.SERIES, pack_series_payload(1, "cpu")),
    ]
    end_guess = FILE_HEADER_SIZE + sum(len(frame) for frame in frames)
    commit = pack_record(
        RecordType.COMMIT,
        pack_commit_payload(1, 3, end_guess + COMMIT_PAYLOAD_SIZE + RECORD_HEADER_SIZE),
    )
    buffer = header_with() + b"".join(frames) + commit
    records, end, problems = scan_records(buffer)
    assert problems == []
    assert end == len(buffer)
    assert unpack_commit_payload(records[-1].payload)[2] == end
