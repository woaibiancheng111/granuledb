"""Physical file format for GranuleDB: 64-byte header, CRC-protected records.

Layout::

    offset 0   b"GRANULEDB\\x00"     10 bytes magic
    offset 10  B   format_version    = 1
    offset 11  B   flags             bit0: 1 = clean shutdown marker
    offset 12  I   header_crc32c     crc32c of bytes [0, 12)
    offset 16  Q   created_ns        i64 nanos
    offset 24  Q   record_count_hint 0 is fine (advisory)
    offset 32  32 bytes reserved (zero)

Records follow the header and are framed as::

    b"RECD" | B rec_type | B flags | I payload_len | I payload_crc32c | <payload>

``scan_records`` is the recovery primitive: it walks the file record by record
and stops at the first record whose magic, length or CRC does not check out,
returning the byte offset just past the last valid record.  A truncated tail
record is therefore simply dropped; nothing raises.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, Iterator, List, Tuple, Union

from .errors import FormatError

#: Anything :func:`crc32c` will accept without a copy.  ``collections.abc.Buffer``
#: only exists from Python 3.12, so the union is written out explicitly: these are
#: the three types the callers actually pass (``bytes`` payload slices,
#: ``bytearray`` header bodies and ``memoryview`` slices of an mmap).
BytesLike = Union[bytes, bytearray, memoryview]

__all__ = [
    "FILE_HEADER_SIZE",
    "FORMAT_VERSION",
    "HEADER_COUNT_HINT_OFFSET",
    "HEADER_CRC_OFFSET",
    "HEADER_CREATED_OFFSET",
    "HEADER_FLAGS_OFFSET",
    "HEADER_MAGIC_OFFSET",
    "HEADER_VERSION_OFFSET",
    "MAGIC",
    "MAX_NAME_LEN",
    "MAX_PAYLOAD_LEN",
    "RECORD_FLAG_CLEAN_SHUTDOWN",
    "RECORD_HEADER_SIZE",
    "RECORD_MAGIC",
    "FileHeader",
    "Record",
    "RecordType",
    "crc32c",
    "iter_records",
    "pack_block_payload",
    "pack_commit_payload",
    "pack_delete_payload",
    "pack_header",
    "pack_record",
    "pack_schema_payload",
    "pack_series_payload",
    "record_total_len",
    "scan_from",
    "scan_records",
    "unpack_block_payload",
    "unpack_commit_payload",
    "unpack_delete_payload",
    "unpack_header",
    "unpack_schema_payload",
    "unpack_series_payload",
]

MAGIC: bytes = b"GRANULEDB\x00"
FORMAT_VERSION: int = 1
FILE_HEADER_SIZE: int = 64

#: Header field offsets; the magic patch below and every reader share these.
HEADER_MAGIC_OFFSET: int = 0
HEADER_VERSION_OFFSET: int = 10
HEADER_FLAGS_OFFSET: int = 11
HEADER_CRC_OFFSET: int = 12
HEADER_CREATED_OFFSET: int = 16
HEADER_COUNT_HINT_OFFSET: int = 24

RECORD_MAGIC: bytes = b"RECD"
#: magic (4) + type (1) + flags (1) + payload length (4) + payload crc (4)
RECORD_HEADER_SIZE: int = 14
MAX_PAYLOAD_LEN: int = 1 << 30

#: Header flag bit0: the file was closed cleanly (all buffered points written).
RECORD_FLAG_CLEAN_SHUTDOWN: int = 0x01

#: Largest series name we accept; mirrors :data:`granuledb.series.MAX_SERIES_NAME`.
MAX_NAME_LEN: int = 4096

#: SCHEMA payload layout: ``u32 schema_version | u16 block_points | u16 reserved``
SCHEMA_PAYLOAD_SIZE: int = 8
SCHEMA_VERSION: int = 1

#: SERIES payload fixed part: id(8) + name_len(2) + flags(1) + reserved(5)
SERIES_FIXED_SIZE: int = 16
#: BLOCK payload fixed part: id(8) + min(8) + max(8) + count(4) + encoded_len(4)
BLOCK_FIXED_SIZE: int = 32
#: DELETE payload: id(8) + start(8) + end(8) + points(8)
DELETE_PAYLOAD_SIZE: int = 32
#: COMMIT payload: record_seq(8) + record_count(8) + end offset(8)
COMMIT_PAYLOAD_SIZE: int = 24
#: ``0x7FFFFFFFFFFFFFFF`` in the DELETE ``end_ns`` slot means "to infinity".
INFINITE_NS: int = (1 << 63) - 1

_I64_MAX = (1 << 63) - 1
_I64_MIN = -(1 << 63)

_HEADER_STRUCT = struct.Struct("<10sBB")
_HEADER_TAIL = struct.Struct("<QQQ")
_RECORD_HEADER = struct.Struct("<4sBBII")
_SCHEMA = struct.Struct("<IHH")
_SERIES_FIXED = struct.Struct("<QHB5s")
_BLOCK_FIXED = struct.Struct("<QqqII")
_DELETE = struct.Struct("<QqqQ")
_COMMIT = struct.Struct("<QQQ")


# ---------------------------------------------------------------------------
# CRC-32C (Castagnoli), table driven
# ---------------------------------------------------------------------------

_CRC32C_POLY: int = 0x82F63B78  # reflected form of 0x1EDC6F41


def _build_crc32c_table() -> List[int]:
    """Build the 256-entry reflected CRC-32C table."""
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ _CRC32C_POLY if crc & 1 else crc >> 1
        table.append(crc)
    return table


_CRC32C_TABLE: Tuple[int, ...] = tuple(_build_crc32c_table())


def crc32c(data: BytesLike) -> int:
    """Return the CRC-32C (Castagnoli) checksum of ``data``.

    ``data`` may be any bytes-like object: ``bytes``, ``bytearray`` or a
    ``memoryview`` slice (a slice of an mmap is the common case).  Init
    ``0xFFFFFFFF``, reflected, final xor ``0xFFFFFFFF``; for example
    ``crc32c(b"123456789") == 0xE3069283``.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("crc32c() needs a bytes-like object, got %r" % type(data))
    crc = 0xFFFFFFFF
    table = _CRC32C_TABLE
    for byte in bytes(data):
        crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


# ---------------------------------------------------------------------------
# header
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileHeader:
    """The 64-byte file header, decoded.

    ``to_dict`` is JSON-safe so the CLI and the HTTP surface can hand it out
    directly.
    """

    format_version: int
    flags: int
    created_ns: int
    record_count_hint: int

    @property
    def clean_shutdown(self) -> bool:
        """True when the writer recorded a clean close."""
        return bool(self.flags & RECORD_FLAG_CLEAN_SHUTDOWN)

    def to_dict(self) -> Dict[str, Union[int, bool]]:
        """Return the header as a JSON-safe dict."""
        return {
            "format_version": self.format_version,
            "flags": self.flags,
            "created_ns": self.created_ns,
            "record_count_hint": self.record_count_hint,
            "clean_shutdown": self.clean_shutdown,
        }


def pack_header(
    *,
    created_ns: int,
    flags: int = 0,
    record_count_hint: int = 0,
    format_version: int = FORMAT_VERSION,
) -> bytes:
    """Build the exactly-64-byte file header.

    Raises :class:`~granuledb.errors.FormatError` when a field does not fit its
    slot (version/flag byte, signed-64 created timestamp, unsigned-64 hint).
    """
    if not 0 <= int(format_version) <= 0xFF:
        raise FormatError("format_version %r does not fit one byte" % (format_version,))
    if not 0 <= int(flags) <= 0xFF:
        raise FormatError("flags %r does not fit one byte" % (flags,))
    created = int(created_ns)
    if created < _I64_MIN or created > _I64_MAX:
        raise FormatError("created_ns %d out of int64 range" % created)
    hint = int(record_count_hint)
    if hint < 0 or hint > (1 << 64) - 1:
        raise FormatError("record_count_hint %d out of uint64 range" % hint)

    body = bytearray(FILE_HEADER_SIZE)
    _HEADER_STRUCT.pack_into(body, 0, MAGIC, int(format_version), int(flags))
    struct.pack_into("<I", body, HEADER_CRC_OFFSET, crc32c(memoryview(bytes(body))[:12]))
    struct.pack_into("<qQQ", body, HEADER_CREATED_OFFSET, created, hint, 0)
    return bytes(body)


def unpack_header(buf: bytes) -> FileHeader:
    """Parse and validate the 64-byte file header.

    Raises :class:`FormatError` on a short buffer, bad magic, unsupported
    version, or a header checksum mismatch.
    """
    if not isinstance(buf, (bytes, bytearray, memoryview)):
        raise FormatError("header buffer must be bytes-like")
    view = bytes(buf)
    if len(view) < FILE_HEADER_SIZE:
        raise FormatError(
            "truncated header: need %d bytes, got %d" % (FILE_HEADER_SIZE, len(view)),
            offset=len(view),
        )
    magic, version, flags = _HEADER_STRUCT.unpack_from(view, 0)
    if magic != MAGIC:
        raise FormatError("bad magic %r; not a GranuleDB file" % (magic,), offset=0)
    stored_crc = struct.unpack_from("<I", view, HEADER_CRC_OFFSET)[0]
    actual_crc = crc32c(view[:HEADER_CRC_OFFSET])
    if stored_crc != actual_crc:
        raise FormatError(
            "header checksum mismatch: stored 0x%08X, computed 0x%08X" % (stored_crc, actual_crc),
            offset=HEADER_CRC_OFFSET,
        )
    if version != FORMAT_VERSION:
        raise FormatError(
            "unsupported format version %d (this build understands %d)" % (version, FORMAT_VERSION),
            offset=HEADER_VERSION_OFFSET,
        )
    created, hint, _tail = _HEADER_TAIL.unpack_from(view, HEADER_CREATED_OFFSET)
    if created > _I64_MAX:
        created -= 1 << 64
    return FileHeader(
        format_version=version,
        flags=flags,
        created_ns=created,
        record_count_hint=hint,
    )


# ---------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------


class RecordType(IntEnum):
    """Record type tags stored in the one-byte ``rec_type`` field."""

    SCHEMA = 1
    SERIES = 2
    BLOCK = 3
    DELETE = 4
    COMMIT = 5


@dataclass(frozen=True)
class Record:
    """One framed record located inside a file buffer."""

    rec_type: int
    offset: int
    payload: memoryview

    @property
    def payload_len(self) -> int:
        """Length of the payload in bytes."""
        return len(self.payload)


def record_total_len(payload_len: int) -> int:
    """Return the on-disk size of a record with ``payload_len`` payload bytes."""
    if payload_len < 0:
        raise FormatError("payload length %d is negative" % payload_len)
    return RECORD_HEADER_SIZE + payload_len


def pack_record(rec_type: int, payload: bytes) -> bytes:
    """Frame ``payload`` as a complete record (header + payload).

    Raises :class:`~granuledb.errors.FormatError` for an unknown type or an
    over-large payload.
    """
    rec_type = int(rec_type)
    if rec_type not in _KNOWN_RECORD_TYPES:
        raise FormatError("unknown record type %d" % rec_type)
    body = bytes(payload)
    if len(body) > MAX_PAYLOAD_LEN:
        raise FormatError(
            "payload of %d bytes exceeds the %d byte limit" % (len(body), MAX_PAYLOAD_LEN)
        )
    return _RECORD_HEADER.pack(RECORD_MAGIC, rec_type, 0, len(body), crc32c(body)) + body


_KNOWN_RECORD_TYPES = frozenset(int(member) for member in RecordType)


def iter_records(buf: bytes, *, start: int = FILE_HEADER_SIZE) -> Iterator[Record]:
    """Yield records from ``buf`` until the first unreadable one.

    Stopping is silent (no exception) so callers can use this for recovery; the
    reason a walk stopped is visible through :func:`scan_records`.
    """
    view = memoryview(buf)
    total = len(view)
    pos = start
    while pos + RECORD_HEADER_SIZE <= total:
        # The magic check first keeps a garbage tail cheap to reject.
        if view[pos : pos + 4] != RECORD_MAGIC:
            return
        rec_type, _flags, length, stored_crc = _RECORD_HEADER.unpack_from(view, pos)[1:]
        if rec_type not in _KNOWN_RECORD_TYPES:
            return
        if length > MAX_PAYLOAD_LEN:
            return
        payload_end = pos + RECORD_HEADER_SIZE + length
        if payload_end > total:
            return
        payload = view[pos + RECORD_HEADER_SIZE : payload_end]
        if crc32c(payload) != stored_crc:
            return
        yield Record(rec_type=rec_type, offset=pos, payload=payload)
        pos = payload_end


def scan_records(buf: bytes) -> Tuple[List[Record], int, List[str]]:
    """Walk every intact record in ``buf``.

    Returns ``(records, end_offset, problems)`` where ``end_offset`` is the byte
    offset just past the last valid record (the only safe truncation point), and
    ``problems`` holds human-readable diagnostics about the damaged tail (empty
    when the walk consumed the whole buffer).  Never raises for damaged input;
    a buffer shorter than the header is reported as a problem.
    """
    view = memoryview(buf)
    total = len(view)
    if total < FILE_HEADER_SIZE:
        return (
            [],
            min(total, FILE_HEADER_SIZE),
            ["header truncated: %d of %d bytes present" % (total, FILE_HEADER_SIZE)],
        )
    return scan_from(buf, start=FILE_HEADER_SIZE)


def scan_from(buf: bytes, *, start: int = FILE_HEADER_SIZE) -> Tuple[List[Record], int, List[str]]:
    """Walk intact records in ``buf`` beginning at byte offset ``start``.

    This is :func:`scan_records` without the header length check, for callers
    that already know where the record area begins -- typically because ``buf``
    is a slice of the file that starts at that offset.  ``Record.offset`` is the
    offset inside ``buf``, so a caller that sliced the file adds its own base.
    Returns ``(records, end_offset, problems)`` and never raises for damaged
    input.
    """
    view = memoryview(buf)
    total = len(view)
    records: List[Record] = []
    problems: List[str] = []
    if start < 0 or start > total:
        return (
            records,
            max(0, min(start, total)),
            ["scan start %d outside a %d byte buffer" % (start, total)],
        )

    pos = start
    while pos < total:
        remaining = total - pos
        if remaining < RECORD_HEADER_SIZE:
            problems.append(
                "truncated record header at offset %d (%d byte(s) left)" % (pos, remaining)
            )
            break
        magic = bytes(view[pos : pos + 4])
        if magic != RECORD_MAGIC:
            problems.append("bad record magic %r at offset %d" % (magic, pos))
            break
        rec_type, flags, length, stored_crc = _RECORD_HEADER.unpack_from(view, pos)[1:]
        if rec_type not in _KNOWN_RECORD_TYPES:
            problems.append("unknown record type %d at offset %d" % (rec_type, pos))
            break
        if flags != 0:
            problems.append("record at offset %d has unexpected flags 0x%02X" % (pos, flags))
        if length > MAX_PAYLOAD_LEN:
            problems.append(
                "record at offset %d declares implausible payload length %d" % (pos, length)
            )
            break
        payload_end = pos + RECORD_HEADER_SIZE + length
        if payload_end > total:
            # ``remaining >= RECORD_HEADER_SIZE`` is guaranteed by the loop guard,
            # so the header itself is always complete here.
            problems.append(
                "truncated record at offset %d: payload needs %d byte(s), %d present"
                % (pos, length, total - pos - RECORD_HEADER_SIZE)
            )
            break
        payload = view[pos + RECORD_HEADER_SIZE : payload_end]
        actual_crc = crc32c(payload)
        if actual_crc != stored_crc:
            problems.append(
                "checksum mismatch at offset %d: stored 0x%08X, computed 0x%08X"
                % (pos, stored_crc, actual_crc)
            )
            break
        records.append(Record(rec_type=rec_type, offset=pos, payload=payload))
        pos = payload_end
    return records, pos, problems


# ---------------------------------------------------------------------------
# payload codecs
#
# The contract fixes the wire layout of every payload; these helpers are the
# single place that knows those offsets so storage.py never re-derives them.
# ---------------------------------------------------------------------------


def pack_schema_payload(*, block_points: int, schema_version: int = SCHEMA_VERSION) -> bytes:
    """Build a SCHEMA payload (``u32 version | u16 block_points | u16 reserved``)."""
    if not 1 <= int(block_points) <= 0xFFFF:
        raise FormatError("block_points %r does not fit the SCHEMA payload" % (block_points,))
    if int(schema_version) != SCHEMA_VERSION:
        raise FormatError("unsupported schema_version %r" % (schema_version,))
    return _SCHEMA.pack(int(schema_version), int(block_points), 0)


def unpack_schema_payload(payload: bytes) -> Tuple[int, int]:
    """Parse a SCHEMA payload into ``(schema_version, block_points)``."""
    if len(payload) != SCHEMA_PAYLOAD_SIZE:
        raise FormatError(
            "SCHEMA payload must be %d bytes, got %d" % (SCHEMA_PAYLOAD_SIZE, len(payload)),
            offset=0,
        )
    version, block_points, _reserved = _SCHEMA.unpack(payload)
    if version != SCHEMA_VERSION:
        raise FormatError("unsupported schema_version %d" % version, offset=0)
    return version, block_points


def pack_series_payload(series_id: int, name: str, flags: int = 0) -> bytes:
    """Build a SERIES payload (``u64 id | u16 len | u8 flags | 5B | name``)."""
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_NAME_LEN or len(encoded) > 0xFFFF:
        raise FormatError(
            "series name of %d bytes exceeds the %d byte limit"
            % (len(encoded), min(MAX_NAME_LEN, 0xFFFF))
        )
    if not 0 <= int(series_id) <= (1 << 64) - 1:
        raise FormatError("series_id %r does not fit uint64" % (series_id,))
    if not 0 <= int(flags) <= 0xFF:
        raise FormatError("series flags %r do not fit one byte" % (flags,))
    return _SERIES_FIXED.pack(int(series_id), len(encoded), int(flags), b"\x00" * 5) + encoded


def unpack_series_payload(payload: bytes) -> Tuple[int, str, int]:
    """Parse a SERIES payload into ``(series_id, name, flags)``."""
    if len(payload) < SERIES_FIXED_SIZE:
        raise FormatError(
            "SERIES payload truncated: %d < %d bytes" % (len(payload), SERIES_FIXED_SIZE),
            offset=0,
        )
    series_id, name_len, flags, _reserved = _SERIES_FIXED.unpack_from(payload, 0)
    if name_len > MAX_NAME_LEN:
        raise FormatError(
            "SERIES name length %d exceeds the %d byte limit" % (name_len, MAX_NAME_LEN),
            offset=8,
        )
    if SERIES_FIXED_SIZE + name_len != len(payload):
        raise FormatError(
            "SERIES payload length mismatch: declared %d, have %d"
            % (name_len, len(payload) - SERIES_FIXED_SIZE),
            offset=10,
        )
    try:
        name = bytes(payload[SERIES_FIXED_SIZE:]).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FormatError(
            "SERIES name is not valid UTF-8: %s" % exc, offset=SERIES_FIXED_SIZE
        ) from None
    return series_id, name, flags


def pack_block_payload(series_id: int, min_ts: int, max_ts: int, encoded: bytes) -> bytes:
    """Build a BLOCK payload (``id | min | max | count | encoded_len | encoded``).

    ``count`` is read back out of the encoded block header, so the two can never
    disagree.
    """
    from .gorilla import block_point_count  # local import: keeps format import-light

    if min_ts < _I64_MIN or min_ts > _I64_MAX:
        raise FormatError("block min_ts %d out of int64 range" % min_ts)
    if max_ts < _I64_MIN or max_ts > _I64_MAX:
        raise FormatError("block max_ts %d out of int64 range" % max_ts)
    if min_ts > max_ts:
        raise FormatError("block min_ts %d is after max_ts %d" % (min_ts, max_ts))
    body = bytes(encoded)
    count = block_point_count(body)
    if len(body) > MAX_PAYLOAD_LEN - BLOCK_FIXED_SIZE:
        raise FormatError("encoded block of %d bytes is too large" % len(body))
    return _BLOCK_FIXED.pack(int(series_id), min_ts, max_ts, count, len(body)) + body


def unpack_block_payload(payload: bytes) -> Tuple[int, int, int, int, memoryview]:
    """Parse a BLOCK payload into ``(id, min_ts, max_ts, count, encoded)``."""
    if len(payload) < BLOCK_FIXED_SIZE:
        raise FormatError(
            "BLOCK payload truncated: %d < %d bytes" % (len(payload), BLOCK_FIXED_SIZE),
            offset=0,
        )
    series_id, min_ts, max_ts, count, encoded_len = _BLOCK_FIXED.unpack_from(payload, 0)
    if BLOCK_FIXED_SIZE + encoded_len != len(payload):
        raise FormatError(
            "BLOCK payload length mismatch: declared %d payload bytes, have %d"
            % (encoded_len, len(payload) - BLOCK_FIXED_SIZE),
            offset=24,
        )
    if count < 1:
        raise FormatError("BLOCK declares %d points" % count, offset=24)
    if min_ts > max_ts:
        raise FormatError("BLOCK min_ts %d is after max_ts %d" % (min_ts, max_ts), offset=8)
    encoded = memoryview(payload)[BLOCK_FIXED_SIZE:]
    return series_id, min_ts, max_ts, count, encoded


def pack_delete_payload(series_id: int, start_ns: int, end_ns: int, points: int) -> bytes:
    """Build a DELETE payload; ``end_ns == INFINITE_NS`` means "to infinity"."""
    if start_ns < _I64_MIN or start_ns > _I64_MAX:
        raise FormatError("delete start_ns %d out of int64 range" % start_ns)
    if end_ns < _I64_MIN or end_ns > _I64_MAX:
        raise FormatError("delete end_ns %d out of int64 range" % end_ns)
    if points < 0 or points > (1 << 64) - 1:
        raise FormatError("delete points %r out of uint64 range" % (points,))
    return _DELETE.pack(int(series_id), start_ns, end_ns, int(points))


def unpack_delete_payload(payload: bytes) -> Tuple[int, int, int, int]:
    """Parse a DELETE payload into ``(id, start_ns, end_ns, points)``."""
    if len(payload) != DELETE_PAYLOAD_SIZE:
        raise FormatError(
            "DELETE payload must be %d bytes, got %d" % (DELETE_PAYLOAD_SIZE, len(payload)),
            offset=0,
        )
    return _DELETE.unpack(payload)


def pack_commit_payload(record_seq: int, record_count: int, end_offset: int) -> bytes:
    """Build a COMMIT payload (``record_seq | record_count | end offset``)."""
    for name, value in (
        ("record_seq", record_seq),
        ("record_count", record_count),
        ("end_offset", end_offset),
    ):
        if value < 0 or value > (1 << 64) - 1:
            raise FormatError("%s %r out of uint64 range" % (name, value))
    return _COMMIT.pack(int(record_seq), int(record_count), int(end_offset))


def unpack_commit_payload(payload: bytes) -> Tuple[int, int, int]:
    """Parse a COMMIT payload into ``(record_seq, record_count, end_offset)``."""
    if len(payload) != COMMIT_PAYLOAD_SIZE:
        raise FormatError(
            "COMMIT payload must be %d bytes, got %d" % (COMMIT_PAYLOAD_SIZE, len(payload)),
            offset=0,
        )
    return _COMMIT.unpack(payload)
