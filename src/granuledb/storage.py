"""Storage engine: one append-only file, one writer, many readers.

Design in one paragraph
-----------------------
The file is a 64-byte header followed by CRC-framed records (see
:mod:`granuledb.format`).  Appends are buffered per series into a pending bucket
and written out as compressed BLOCK records of ``block_points`` points each.  The
in-memory index (:class:`_SeriesState`) is a pure projection of the records in the
file: block extents plus a write ordinal per point, tombstones, and counters.
Rebuilding it is exactly "replay every record", which is what :meth:`Store.open`
does and what :meth:`Store.refresh` extends by replaying only the new tail, so the
index and the file cannot disagree beyond one un-refreshed tail.

Ordering and duplicate resolution
---------------------------------
Every block records the write ordinal of its first point; the ordinal of point
``i`` inside a block is ``base_ordinal + i`` (points inside a block are strictly
increasing in time, so index order is write order).  A read merges per-block
streams with :func:`heapq.merge` on ``(ts, ordinal, value)`` and keeps the last
value for each timestamp: *last written wins*, deterministically, before and
after a reopen.

Locking
-------
The writer takes a non-blocking exclusive lock on ``<path>.granule-lock``
(``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere).  Readers take no lock
at all, which is why they can read while a writer holds one.
"""

from __future__ import annotations

import bisect
import heapq
import mmap
import os
import pathlib
import threading
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from . import format as fmt
from . import gorilla
from . import series as seriesmod
from .errors import (
    CorruptionError,
    EncodingError,
    FormatError,
    GranuleError,
    LockError,
    SchemaError,
    StoreClosedError,
)

__all__ = [
    "DEFAULT_BLOCK_POINTS",
    "LOCK_SUFFIX",
    "MAX_BLOCK_POINTS",
    "CompactReport",
    "SeriesMeta",
    "Store",
    "StoreStats",
    "VerifyReport",
]

DEFAULT_BLOCK_POINTS: int = 1024
MAX_BLOCK_POINTS: int = 65536
LOCK_SUFFIX: str = ".granule-lock"

_INF: int = (1 << 63) - 1
_I64_MIN: int = -(1 << 63)
_I64_MAX: int = (1 << 63) - 1

_REC_OVERHEAD: int = fmt.RECORD_HEADER_SIZE

PathLike = Union[str, "os.PathLike[str]"]


# ---------------------------------------------------------------------------
# platform locking
# ---------------------------------------------------------------------------

# The locking modules are imported per platform and held in ``Any`` typed
# variables: ``msvcrt`` has no stubs at all and ``fcntl`` is absent from the
# Windows stdlib, so a precise type would make one of the two branches
# unreachable for the type checker on whichever platform it analyses.
if os.name == "nt":
    import msvcrt

    _msvcrt: Any = msvcrt
    _fcntl: Any = None
else:  # pragma: no cover - exercised on POSIX only
    _msvcrt = None
    try:
        import fcntl

        _fcntl = fcntl
    except ImportError:  # pragma: no cover - exotic platform
        _fcntl = None


class _StoreLock:
    """Non-blocking exclusive lock on a sidecar file.

    The lock file is a rendezvous point only; its contents are irrelevant.  On
    Windows ``msvcrt.locking`` locks a byte range starting at the current file
    position, so the position is rewound and the file is nudged to one byte
    before the lock is taken.
    """

    __slots__ = ("_fd", "_path")

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._fd = -1

    def acquire(self) -> None:
        """Take the lock, or raise :class:`LockError` immediately."""
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        try:
            if os.fstat(fd).st_size < 1:
                os.write(fd, b"\x00")
            os.lseek(fd, 0, os.SEEK_SET)
            if _msvcrt is not None:
                _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
            elif _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise LockError("store is locked by another writer: %s" % self._path) from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        """Release the lock (best effort) and close the lock file."""
        fd = self._fd
        self._fd = -1
        if fd < 0:
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if _msvcrt is not None:
                try:
                    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                except OSError:  # pragma: no cover - already gone
                    pass
            elif _fcntl is not None:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:  # pragma: no cover - already gone
                    pass
        finally:
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - already closed
                pass

    @property
    def held(self) -> bool:
        """True while this object holds the lock."""
        return self._fd >= 0


# ---------------------------------------------------------------------------
# index structures
# ---------------------------------------------------------------------------


class _Tombstones:
    """Sorted, merged half-open ``[lo, hi)`` interval set with fast lookup."""

    __slots__ = ("_ends", "_starts")

    def __init__(self, intervals: Optional[Iterable[Tuple[int, int]]] = None) -> None:
        merged: List[Tuple[int, int]] = []
        for lo, hi in sorted(intervals or ()):
            if hi <= lo:
                continue
            if merged and lo <= merged[-1][1]:
                if hi > merged[-1][1]:
                    merged[-1] = (merged[-1][0], hi)
            else:
                merged.append((lo, hi))
        self._starts = [lo for lo, _ in merged]
        self._ends = [hi for _, hi in merged]

    def __contains__(self, ts: object) -> bool:
        starts = self._starts
        if not starts or not isinstance(ts, int):
            return False
        index = bisect.bisect_right(starts, ts) - 1
        return index >= 0 and ts < self._ends[index]

    def __len__(self) -> int:
        return len(self._starts)

    def intervals(self) -> List[Tuple[int, int]]:
        """Return the merged intervals as a list of ``(lo, hi)`` tuples."""
        return list(zip(self._starts, self._ends))


@dataclass
class _BlockRef:
    """Where one BLOCK record lives and what it covers."""

    offset: int
    payload_len: int
    min_ts: int
    max_ts: int
    count: int
    base_ordinal: int

    @property
    def record_len(self) -> int:
        """Total on-disk size of the BLOCK record, framing included."""
        return _REC_OVERHEAD + self.payload_len


@dataclass
class _Pending:
    """Points accepted by :meth:`Store.append` but not yet written as a block."""

    timestamps: List[int] = field(default_factory=list)
    values: List[float] = field(default_factory=list)
    first_ordinal: int = 0

    def __len__(self) -> int:
        return len(self.timestamps)

    def clear(self) -> None:
        """Drop every buffered point."""
        del self.timestamps[:]
        del self.values[:]
        self.first_ordinal = 0


@dataclass
class _SeriesState:
    """In-memory projection of every record belonging to one series."""

    name: str
    metric: str
    labels: Dict[str, str]
    series_id: int
    blocks: List[_BlockRef] = field(default_factory=list)
    tombstones: _Tombstones = field(default_factory=_Tombstones)
    points: int = 0
    deleted: int = 0
    recorded: bool = False
    series_offset: int = 0
    series_bytes: int = 0
    delete_bytes: int = 0

    def add_block(self, block: _BlockRef) -> None:
        """Register a block and account for its stored points."""
        self.blocks.append(block)
        self.points += block.count

    def add_delete(self, lo: int, hi: int, marked: int, record_bytes: int) -> None:
        """Register a tombstone, its marked point count and its record size."""
        self.tombstones = _Tombstones(list(self.tombstones.intervals()) + [(lo, hi)])
        self.points -= marked
        if self.points < 0:
            self.points = 0
        self.deleted += marked
        self.delete_bytes += record_bytes

    @property
    def block_bytes(self) -> int:
        """Bytes occupied by every BLOCK record of this series."""
        return sum(block.record_len for block in self.blocks)

    @property
    def size_bytes(self) -> int:
        """Bytes attributable to this series: SERIES + BLOCK + DELETE records."""
        return self.series_bytes + self.block_bytes + self.delete_bytes

    def bounds(self) -> Tuple[Optional[int], Optional[int]]:
        """Timestamp extent of the stored blocks, or ``(None, None)`` when empty."""
        if not self.blocks or self.points <= 0:
            return None, None
        return (
            min(block.min_ts for block in self.blocks),
            max(block.max_ts for block in self.blocks),
        )

    def meta(self) -> "SeriesMeta":
        """Snapshot this state as a :class:`SeriesMeta`."""
        low, high = self.bounds()
        return SeriesMeta(
            name=self.name,
            metric=self.metric,
            labels=dict(self.labels),
            points=self.points,
            blocks=len(self.blocks),
            size_bytes=self.size_bytes,
            min_ts=low,
            max_ts=high,
        )


# ---------------------------------------------------------------------------
# public value objects
# ---------------------------------------------------------------------------


@dataclass
class SeriesMeta:
    """Public, JSON-safe description of one series."""

    name: str
    metric: str
    labels: Dict[str, str]
    points: int
    blocks: int
    size_bytes: int
    min_ts: Optional[int]
    max_ts: Optional[int]

    def to_dict(self) -> Dict[str, object]:
        """Return the metadata as a JSON-safe dict."""
        return {
            "name": self.name,
            "metric": self.metric,
            "labels": dict(self.labels),
            "points": self.points,
            "blocks": self.blocks,
            "size_bytes": self.size_bytes,
            "min_ts": self.min_ts,
            "max_ts": self.max_ts,
        }


@dataclass
class StoreStats:
    """Public, JSON-safe summary of a store."""

    path: str
    format_version: int
    created_ns: int
    series_count: int
    block_count: int
    record_count: int
    points: int
    size_bytes: int
    min_ts: Optional[int]
    max_ts: Optional[int]
    deleted_points: int
    lock_state: str

    def to_dict(self) -> Dict[str, object]:
        """Return the stats as a JSON-safe dict."""
        return {
            "path": self.path,
            "format_version": self.format_version,
            "created_ns": self.created_ns,
            "series_count": self.series_count,
            "block_count": self.block_count,
            "record_count": self.record_count,
            "points": self.points,
            "size_bytes": self.size_bytes,
            "min_ts": self.min_ts,
            "max_ts": self.max_ts,
            "deleted_points": self.deleted_points,
            "lock_state": self.lock_state,
        }


@dataclass
class VerifyReport:
    """Result of :meth:`Store.verify`."""

    ok: bool
    header_ok: bool
    record_count: int
    series_count: int
    block_count: int
    points: int
    wasted_bytes: int
    errors: List[str]
    repairs: List[str]
    duration_ms: float

    def to_dict(self) -> Dict[str, object]:
        """Return the report as a JSON-safe dict."""
        return {
            "ok": self.ok,
            "header_ok": self.header_ok,
            "record_count": self.record_count,
            "series_count": self.series_count,
            "block_count": self.block_count,
            "points": self.points,
            "wasted_bytes": self.wasted_bytes,
            "errors": list(self.errors),
            "repairs": list(self.repairs),
            "duration_ms": self.duration_ms,
        }


@dataclass
class CompactReport:
    """Result of :meth:`Store.compact`."""

    before_bytes: int
    after_bytes: int
    series: int
    blocks: int
    points: int
    records_before: int
    records_after: int
    duration_ms: float
    output_path: str

    def to_dict(self) -> Dict[str, object]:
        """Return the report as a JSON-safe dict."""
        return {
            "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes,
            "series": self.series,
            "blocks": self.blocks,
            "points": self.points,
            "records_before": self.records_before,
            "records_after": self.records_after,
            "duration_ms": self.duration_ms,
            "output_path": self.output_path,
        }


# ---------------------------------------------------------------------------
# the store
# ---------------------------------------------------------------------------


class Store:
    """A single-file embedded time-series store.

    Open it with :meth:`Store.open`; it works as a context manager and closes
    (flushing buffered points, writing a COMMIT record, releasing the writer
    lock) on exit::

        with Store.open("metrics.granule") as store:
            store.append('http_total{job="api"}', [1, 2], [1.0, 2.0])
    """

    def __init__(
        self,
        path: PathLike,
        *,
        create: bool,
        readonly: bool,
        block_points: int,
        sync_on_write: bool,
        allow_recovery: bool,
    ) -> None:
        self._path = pathlib.Path(os.fspath(path))
        self._create = bool(create)
        self._readonly = bool(readonly)
        self._sync_on_write = bool(sync_on_write)
        self._allow_recovery = bool(allow_recovery)
        self._block_points = _check_block_points(block_points)

        self._lock = threading.RLock()
        self._closed = False
        self._fd = -1
        self._mmap: Optional[mmap.mmap] = None
        self._file_lock: Optional[_StoreLock] = None

        self._header: Optional[fmt.FileHeader] = None
        self._series: Dict[str, _SeriesState] = {}
        self._series_by_id: Dict[int, _SeriesState] = {}
        self._pending: Dict[str, _Pending] = {}
        self._next_series_id = 1
        self._next_ordinal = 0
        self._end_offset = fmt.FILE_HEADER_SIZE
        self._record_count = 0
        self._commit_seq = 0
        self._problems: List[str] = []
        self._repairs: List[str] = []

        self._open()

    # -- construction ------------------------------------------------------

    @classmethod
    def open(
        cls,
        path: PathLike,
        *,
        create: bool = True,
        readonly: bool = False,
        block_points: int = DEFAULT_BLOCK_POINTS,
        sync_on_write: bool = False,
        allow_recovery: bool = True,
    ) -> "Store":
        """Open (and by default create) a store at ``path``.

        Parameters
        ----------
        path:
            File to open.  With ``create`` the parent directory is created too.
        create:
            Create a fresh store when the file is missing or empty.  With
            ``create=False`` a missing file raises
            :class:`~granuledb.errors.FormatError`.
        readonly:
            Open read-only.  Readers take no lock, so they may open while a
            writer holds the exclusive one.
        block_points:
            Points per compressed block, used for new blocks in this session.
        sync_on_write:
            Flush and ``fsync`` after every :meth:`append` call.
        allow_recovery:
            Truncate a torn tail on a writable open.  With ``False`` a damaged
            tail raises :class:`~granuledb.errors.CorruptionError` instead.

        Raises
        ------
        LockError
            When another writer already holds the lock.
        FormatError
            On a missing file (``create=False``), bad magic, a truncated
            header, or an unsupported format version.
        """
        return cls(
            path,
            create=create,
            readonly=readonly,
            block_points=block_points,
            sync_on_write=sync_on_write,
            allow_recovery=allow_recovery,
        )

    def _open(self) -> None:
        """Open the underlying file and build the index."""
        if self._readonly:
            self._open_readonly()
        else:
            self._open_writable()

    def _open_readonly(self) -> None:
        """Open the data file read-only and replay it through a read-only mmap."""
        if not self._path.exists():
            raise FormatError("no such store file: %s" % self._path)
        fd = os.open(str(self._path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            self._fd = fd
            size = os.fstat(fd).st_size
            if size < fmt.FILE_HEADER_SIZE:
                raise FormatError(
                    "truncated header: %d byte(s) present, need %d" % (size, fmt.FILE_HEADER_SIZE),
                    offset=size,
                )
            self._map_readonly(size)
            self._header = fmt.unpack_header(self._read_range(0, fmt.FILE_HEADER_SIZE))
            self._rebuild()
        except BaseException:
            self._release_fds()
            raise

    def _open_writable(self) -> None:
        """Create or recover the data file, take the writer lock, replay it."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock = _StoreLock(pathlib.Path(str(self._path) + LOCK_SUFFIX))
        lock.acquire()
        self._file_lock = lock
        existed = self._path.exists()
        fd = os.open(
            str(self._path),
            os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
            0o644,
        )
        self._fd = fd
        try:
            size = os.fstat(fd).st_size
            if size == 0:
                if not self._create and not existed:
                    raise FormatError("no such store file: %s" % self._path)
                self._create_fresh()
            else:
                if size < fmt.FILE_HEADER_SIZE:
                    raise FormatError(
                        "truncated header: %d byte(s) present, need %d"
                        % (size, fmt.FILE_HEADER_SIZE),
                        offset=size,
                    )
                self._header = fmt.unpack_header(self._read_range(0, fmt.FILE_HEADER_SIZE))
                self._rebuild()
                self._recover_tail()
                self._mark_dirty()
        except BaseException:
            self._release_fds()
            raise

    def _create_fresh(self) -> None:
        """Write the header and SCHEMA record for a brand-new store."""
        header = fmt.pack_header(created_ns=time.time_ns(), flags=0)
        schema = fmt.pack_record(
            fmt.RecordType.SCHEMA,
            fmt.pack_schema_payload(block_points=self._block_points),
        )
        self._fd_write(0, header + schema)
        self._end_offset = fmt.FILE_HEADER_SIZE + len(schema)
        self._record_count = 1
        self._next_series_id = 1
        self._next_ordinal = 0
        self._header = fmt.unpack_header(header)

    def _recover_tail(self) -> None:
        """Truncate bytes past the last intact record, honouring recovery policy."""
        if self._end_offset >= self._size():
            self._problems = []
            return
        size = self._size()
        reason = self._problems[0] if self._problems else "unparsable tail"
        detail = "torn tail: %d byte(s) after offset %d dropped (%s)" % (
            size - self._end_offset,
            self._end_offset,
            reason,
        )
        if not self._allow_recovery:
            raise CorruptionError("%s; recovery is disabled" % detail, offset=self._end_offset)
        os.ftruncate(self._fd, self._end_offset)
        self._repairs.append(detail)
        self._problems = []

    def _mark_dirty(self) -> None:
        """Clear the clean-shutdown bit so an abrupt exit is detectable."""
        header = self._header
        if header is None or not header.clean_shutdown:
            return
        self._write_header(flags=header.flags & ~fmt.RECORD_FLAG_CLEAN_SHUTDOWN)

    def _write_header(self, *, flags: int) -> None:
        """Rewrite the 64-byte header (checksum included) in place."""
        header = self._header
        if header is None:  # pragma: no cover - header always exists by then
            raise FormatError("header is not initialised")
        raw = fmt.pack_header(
            created_ns=header.created_ns,
            flags=flags,
            record_count_hint=self._record_count,
            format_version=header.format_version,
        )
        self._fd_write(0, raw)
        self._header = fmt.unpack_header(raw)

    # -- low level I/O -----------------------------------------------------

    def _map_readonly(self, size: int) -> None:
        """(Re)create the read-only mapping used by reader stores."""
        if self._mmap is not None:
            self._mmap.close()
            self._mmap = None
        if size > 0:
            self._mmap = mmap.mmap(self._fd, 0, access=mmap.ACCESS_READ)

    def _size(self) -> int:
        """Current on-disk size of the data file."""
        if self._fd < 0:
            return 0
        return os.fstat(self._fd).st_size

    def _read_range(self, offset: int, length: int) -> bytes:
        """Read exactly ``length`` bytes at ``offset``, or raise."""
        if length <= 0:
            return b""
        mapping = self._mmap
        if mapping is not None:
            end = offset + length
            if end > len(mapping):
                raise FormatError(
                    "read past end of file: %d + %d > %d" % (offset, length, len(mapping)),
                    offset=offset,
                )
            return bytes(mapping[offset:end])
        chunks: List[bytes] = []
        remaining = length
        position = offset
        while remaining > 0:
            os.lseek(self._fd, position, os.SEEK_SET)
            chunk = os.read(self._fd, remaining)
            if not chunk:
                raise FormatError(
                    "short read at offset %d: expected %d byte(s), got %d"
                    % (offset, length, length - remaining),
                    offset=offset,
                )
            chunks.append(chunk)
            position += len(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _fd_write(self, offset: int, data: bytes) -> None:
        """Write ``data`` at ``offset``, looping until every byte is out."""
        _write_all(self._fd, offset, data)

    def _append_record(self, raw: bytes) -> int:
        """Append one already-framed record, returning the offset it landed at."""
        offset = self._end_offset
        self._fd_write(offset, raw)
        self._end_offset = offset + len(raw)
        self._record_count += 1
        return offset

    # -- index replay ------------------------------------------------------

    def _rebuild(self) -> None:
        """Rebuild the whole index from the file contents."""
        self._series = {}
        self._series_by_id = {}
        self._pending = {}
        self._next_series_id = 1
        self._next_ordinal = 0
        self._end_offset = fmt.FILE_HEADER_SIZE
        self._record_count = 0
        self._commit_seq = 0
        self._problems = []
        self._replay_tail()

    def _replay_tail(self) -> None:
        """Scan and apply every record after the last known end offset."""
        start = self._end_offset
        size = self._size()
        if start >= size:
            return
        buffer = self._read_range(start, size - start)
        records, consumed, problems = fmt.scan_from(buffer, start=0)
        self._problems.extend(problems)
        for record in records:
            self._apply_record(record, base=start)
        self._record_count += len(records)
        self._end_offset = start + consumed

    def _apply_record(self, record: fmt.Record, *, base: int) -> None:
        """Fold one scanned record into the in-memory index."""
        offset = base + record.offset
        try:
            kind = record.rec_type
            if kind == fmt.RecordType.SCHEMA:
                self._apply_schema(record.payload)
            elif kind == fmt.RecordType.SERIES:
                self._apply_series(record.payload, offset)
            elif kind == fmt.RecordType.BLOCK:
                self._apply_block(record.payload, offset)
            elif kind == fmt.RecordType.DELETE:
                self._apply_delete(record.payload, offset)
            elif kind == fmt.RecordType.COMMIT:
                self._apply_commit(record.payload)
            else:  # pragma: no cover - scan_from rejects unknown types
                self._problems.append("unknown record type %d at offset %d" % (kind, offset))
        except FormatError as exc:
            self._problems.append("record at offset %d: %s" % (offset, exc))

    def _apply_schema(self, payload: memoryview) -> None:
        """Adopt the block size recorded in a SCHEMA record."""
        _version, block_points = fmt.unpack_schema_payload(bytes(payload))
        if 1 <= block_points <= MAX_BLOCK_POINTS:
            self._block_points = block_points

    def _apply_series(self, payload: memoryview, offset: int) -> None:
        """Register (or re-register) a series."""
        series_id, name, _flags = fmt.unpack_series_payload(bytes(payload))
        existing = self._series_by_id.get(series_id)
        if existing is not None and existing.name != name:
            raise FormatError("series id %d is already bound to %r" % (series_id, existing.name))
        state = self._series.get(name)
        if state is None:
            metric, labels = seriesmod.parse_series_name(name)
            state = _SeriesState(
                name=name,
                metric=metric,
                labels=labels,
                series_id=series_id,
            )
            self._series[name] = state
            self._series_by_id[series_id] = state
        state.recorded = True
        state.series_offset = offset
        state.series_bytes = _REC_OVERHEAD + len(payload)
        if series_id >= self._next_series_id:
            self._next_series_id = series_id + 1

    def _apply_block(self, payload: memoryview, offset: int) -> None:
        """Register a BLOCK record and assign its write ordinals."""
        series_id, min_ts, max_ts, count, _encoded = fmt.unpack_block_payload(bytes(payload))
        state = self._series_by_id.get(series_id)
        if state is None:
            raise FormatError("BLOCK references unknown series id %d" % series_id)
        block = _BlockRef(
            offset=offset,
            payload_len=len(payload),
            min_ts=min_ts,
            max_ts=max_ts,
            count=count,
            base_ordinal=self._next_ordinal,
        )
        self._next_ordinal += count
        state.add_block(block)

    def _apply_delete(self, payload: memoryview, offset: int) -> None:
        """Register a DELETE tombstone."""
        series_id, start_ns, end_ns, marked = fmt.unpack_delete_payload(bytes(payload))
        state = self._series_by_id.get(series_id)
        if state is None:
            raise FormatError("DELETE references unknown series id %d" % series_id)
        state.add_delete(start_ns, end_ns, marked, _REC_OVERHEAD + len(payload))

    def _apply_commit(self, payload: memoryview) -> None:
        """Track the last COMMIT sequence number."""
        record_seq, _count, _end = fmt.unpack_commit_payload(bytes(payload))
        if record_seq > self._commit_seq:
            self._commit_seq = record_seq

    # -- properties and lifecycle -----------------------------------------

    @property
    def path(self) -> pathlib.Path:
        """Path of the store file."""
        return self._path

    @property
    def closed(self) -> bool:
        """True once :meth:`close` has run."""
        return self._closed

    @property
    def readonly(self) -> bool:
        """True for a read-only store."""
        return self._readonly

    @property
    def block_points(self) -> int:
        """Points per compressed block for this store."""
        return self._block_points

    def __enter__(self) -> "Store":
        """Enter the context manager."""
        self._ensure_open()
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the store, flushing buffered points."""
        self.close()

    def _ensure_open(self) -> None:
        """Raise :class:`StoreClosedError` when the store is closed."""
        if self._closed:
            raise StoreClosedError("store is closed: %s" % self._path)

    def _ensure_writable(self) -> None:
        """Raise when the store is closed or opened read-only."""
        self._ensure_open()
        if self._readonly:
            raise GranuleError("store is read-only: %s" % self._path)

    def _release_fds(self) -> None:
        """Close the mapping, the data fd and the writer lock, ignoring errors."""
        if self._mmap is not None:
            try:
                self._mmap.close()
            except (BufferError, ValueError):  # pragma: no cover - defensive
                pass
            self._mmap = None
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:  # pragma: no cover - already closed
                pass
            self._fd = -1
        if self._file_lock is not None:
            self._file_lock.release()
            self._file_lock = None

    def close(self) -> None:
        """Flush buffered points, write a COMMIT record, and release the lock."""
        with self._lock:
            if self._closed:
                return
            try:
                if not self._readonly:
                    self.flush()
                    commit = fmt.pack_record(
                        fmt.RecordType.COMMIT,
                        fmt.pack_commit_payload(
                            self._commit_seq + 1, self._record_count, self._end_offset
                        ),
                    )
                    self._append_record(commit)
                    self._commit_seq += 1
                    self._write_header(flags=fmt.RECORD_FLAG_CLEAN_SHUTDOWN)
                    try:
                        os.fsync(self._fd)
                    except OSError:  # pragma: no cover - fsync unsupported
                        pass
            finally:
                self._release_fds()
                self._closed = True

    def sync(self) -> None:
        """Force the data file to stable storage."""
        with self._lock:
            self._ensure_open()
            if self._readonly or self._fd < 0:
                return
            try:
                os.fsync(self._fd)
            except OSError:  # pragma: no cover - fsync unsupported
                pass

    # -- writing -----------------------------------------------------------

    def append(self, series: str, timestamps: Sequence[int], values: Sequence[float]) -> int:
        """Append points to ``series``, returning how many were accepted.

        Points inside one call must be strictly increasing in time; appending a
        point at or before the last buffered one closes the current block and
        starts a new one (out-of-order appends are legal and merge on read).
        Values must be finite.  Buffered points become durable blocks on
        :meth:`flush`, :meth:`close`, or when the block fills up.

        Raises
        ------
        EncodingError
            Length mismatch, non-integer / non-increasing / out-of-range
            timestamps, or a non-finite value.
        SchemaError
            The series name is not a valid canonical series name.
        """
        name = _canonical_series_name(series)
        stamps, floats = _validate_points(timestamps, values)
        accepted = len(stamps)
        with self._lock:
            self._ensure_writable()
            if accepted == 0:
                return 0
            state = self._series.get(name)
            if state is None:
                state = self._new_series(name)
            pending = self._pending_bucket(name, state)
            if pending.timestamps and stamps[0] <= pending.timestamps[-1]:
                self._flush_series(name, state)
                pending = self._pending_bucket(name, state)
            for stamp, value in zip(stamps, floats):
                pending.timestamps.append(stamp)
                pending.values.append(value)
                self._next_ordinal += 1
                if len(pending.timestamps) >= self._block_points:
                    self._flush_series(name, state)
                    pending = self._pending_bucket(name, state)
            if not pending.timestamps:
                self._pending.pop(name, None)
            if self._sync_on_write:
                self.flush()
                self.sync()
        return accepted

    def _pending_bucket(self, name: str, state: _SeriesState) -> _Pending:
        """Return the pending bucket for ``name``, creating it when needed."""
        pending = self._pending.get(name)
        if pending is None:
            pending = _Pending(first_ordinal=self._next_ordinal)
            self._pending[name] = pending
        return pending

    def append_many(self, batches: Iterable[Tuple[str, Sequence[int], Sequence[float]]]) -> int:
        """Append several ``(series, timestamps, values)`` batches in order."""
        total = 0
        for name, timestamps, values in batches:
            total += self.append(name, timestamps, values)
        return total

    def _new_series(self, name: str) -> _SeriesState:
        """Create an in-memory series entry (no record written yet)."""
        metric, labels = seriesmod.parse_series_name(name)
        series_id = self._next_series_id
        self._next_series_id += 1
        state = _SeriesState(name=name, metric=metric, labels=labels, series_id=series_id)
        self._series[name] = state
        self._series_by_id[series_id] = state
        return state

    def _ensure_series_record(self, state: _SeriesState) -> None:
        """Write the SERIES record the first time a series needs one."""
        if state.recorded:
            return
        raw = fmt.pack_record(
            fmt.RecordType.SERIES,
            fmt.pack_series_payload(state.series_id, state.name),
        )
        offset = self._append_record(raw)
        state.recorded = True
        state.series_offset = offset
        state.series_bytes = len(raw)

    def _flush_series(self, name: str, state: _SeriesState) -> None:
        """Write and drop the pending bucket of one series."""
        pending = self._pending.pop(name, None)
        if pending is None or not pending.timestamps:
            return
        self._ensure_series_record(state)
        stamps = pending.timestamps
        floats = pending.values
        step = self._block_points
        for begin in range(0, len(stamps), step):
            end = min(begin + step, len(stamps))
            self._write_block(
                state,
                stamps[begin:end],
                floats[begin:end],
                pending.first_ordinal + begin,
            )
        pending.clear()

    def _write_block(
        self,
        state: _SeriesState,
        timestamps: List[int],
        values: List[float],
        base_ordinal: int,
    ) -> None:
        """Encode and append one BLOCK record, then index it."""
        encoded = gorilla.encode_block(timestamps, values)
        payload = fmt.pack_block_payload(state.series_id, timestamps[0], timestamps[-1], encoded)
        raw = fmt.pack_record(fmt.RecordType.BLOCK, payload)
        offset = self._append_record(raw)
        state.add_block(
            _BlockRef(
                offset=offset,
                payload_len=len(payload),
                min_ts=timestamps[0],
                max_ts=timestamps[-1],
                count=len(timestamps),
                base_ordinal=base_ordinal,
            )
        )

    def flush(self) -> None:
        """Write every buffered point to the file as compressed blocks."""
        with self._lock:
            self._ensure_open()
            if self._readonly:
                return
            for name, state in list(self._series.items()):
                if name in self._pending:
                    self._flush_series(name, state)

    def _flush_pending_targeted(self, name: str) -> None:
        """Flush the buffered points of one series, if any are buffered."""
        if self._readonly or self._closed:
            return
        state = self._series.get(name)
        if state is not None and name in self._pending:
            self._flush_series(name, state)

    def _flush_pending_all(self) -> None:
        """Flush every buffered series so the index matches the file."""
        if self._readonly or self._closed:
            return
        for name, state in list(self._series.items()):
            if name in self._pending:
                self._flush_series(name, state)

    # -- deletion ----------------------------------------------------------

    def delete(
        self,
        series: str,
        *,
        start: Optional[int] = None,
        end: Optional[int] = None,
    ) -> int:
        """Tombstone the half-open range ``[start, end)`` of one series.

        Buffered points are flushed first so the returned count covers them.
        Returns the number of live points the tombstone covers.  The tombstone
        applies at read time, so a later write to the same timestamps stays
        hidden as well.
        """
        name = _canonical_series_name(series)
        low = _I64_MIN if start is None else _coerce_bound(start, "start")
        high = _INF if end is None else _coerce_bound(end, "end")
        with self._lock:
            self._ensure_writable()
            state = self._series.get(name)
            if state is None or high <= low:
                return 0
            if name in self._pending:
                self._flush_series(name, state)
            marked = self._count_live(state, low, high)
            # The range is recorded even when it currently hides nothing: a future
            # write into it must stay hidden.
            payload = fmt.pack_delete_payload(state.series_id, low, high, marked)
            raw = fmt.pack_record(fmt.RecordType.DELETE, payload)
            self._ensure_series_record(state)
            self._append_record(raw)
            state.add_delete(low, high, marked, len(raw))
            return marked

    def _count_live(self, state: _SeriesState, low: int, high: int) -> int:
        """Count points currently alive inside ``[low, high)``."""
        total = 0
        for _item in self._iter_state(state, low, high):
            total += 1
        return total

    # -- reading -----------------------------------------------------------

    def read(
        self,
        series: str,
        *,
        start: Optional[int] = None,
        end: Optional[int] = None,
    ) -> Iterator[Tuple[int, float]]:
        """Iterate ``(timestamp, value)`` pairs of one series in ascending time.

        The range is half-open ``[start, end)``; ``None`` means unbounded.  Blocks
        written out of order are merged, duplicate timestamps collapse to the
        last-written value, and DELETE tombstones are applied.  An unknown series
        yields nothing.  Buffered points of this series are flushed first so a
        read always sees everything that was appended.
        """
        self._ensure_open()
        name = _canonical_series_name(series)
        low = _I64_MIN if start is None else _coerce_bound(start, "start")
        high = _INF if end is None else _coerce_bound(end, "end")
        with self._lock:
            self._flush_pending_targeted(name)
            state = self._series.get(name)
            if state is None or high <= low:
                return iter(())
            blocks = list(state.blocks)
            tombstones = state.tombstones
        return self._merge(blocks, tombstones, low, high)

    def _merge(
        self,
        blocks: List[_BlockRef],
        tombstones: _Tombstones,
        low: int,
        high: int,
    ) -> Iterator[Tuple[int, float]]:
        """Merge per-block streams into one ordered, de-duplicated stream."""
        streams = [
            self._iter_block(block, tombstones, low, high)
            for block in blocks
            if block.max_ts >= low and block.min_ts < high
        ]
        last_ts: Optional[int] = None
        last_value = 0.0
        for stamp, _ordinal, value in heapq.merge(*streams):
            if last_ts == stamp:
                last_value = value
                continue
            if last_ts is not None:
                yield last_ts, last_value
            last_ts = stamp
            last_value = value
        if last_ts is not None:
            yield last_ts, last_value

    def _iter_block(
        self,
        block: _BlockRef,
        tombstones: _Tombstones,
        low: int,
        high: int,
    ) -> Iterator[Tuple[int, int, float]]:
        """Yield ``(ts, ordinal, value)`` for one block inside the range."""
        payload = self._read_range(block.offset + fmt.RECORD_HEADER_SIZE, block.payload_len)
        _sid, _min_ts, _max_ts, count, encoded = fmt.unpack_block_payload(payload)
        timestamps, values = gorilla.decode_block(bytes(encoded))
        if len(timestamps) != count:  # pragma: no cover - header/list mismatch
            raise CorruptionError(
                "block at offset %d declares %d points but decodes %d"
                % (block.offset, count, len(timestamps)),
                offset=block.offset,
            )
        base = block.base_ordinal
        for index in range(count):
            stamp = timestamps[index]
            if stamp < low or stamp >= high:
                continue
            if stamp in tombstones:
                continue
            yield stamp, base + index, values[index]

    def _iter_state(
        self, state: _SeriesState, low: int, high: int
    ) -> Iterator[Tuple[int, int, float]]:
        """Yield ``(ts, ordinal, value)`` for every block of ``state`` in range."""
        streams = [
            self._iter_block(block, state.tombstones, low, high)
            for block in state.blocks
            if block.max_ts >= low and block.min_ts < high
        ]
        for item in heapq.merge(*streams):
            yield item

    # -- metadata ----------------------------------------------------------

    def series(self) -> List[SeriesMeta]:
        """Return metadata for every series, in first-appearance order."""
        with self._lock:
            self._ensure_open()
            self._flush_pending_all()
            return [state.meta() for state in self._series.values()]

    def stats(self) -> StoreStats:
        """Return a summary of the store, including the on-disk size."""
        with self._lock:
            self._ensure_open()
            self._flush_pending_all()
            points = sum(state.points for state in self._series.values())
            blocks = sum(len(state.blocks) for state in self._series.values())
            deleted = sum(state.deleted for state in self._series.values())
            lows = [state.bounds()[0] for state in self._series.values()]
            highs = [state.bounds()[1] for state in self._series.values()]
            lower = min((low for low in lows if low is not None), default=None)
            upper = max((high for high in highs if high is not None), default=None)
            header = self._header
            return StoreStats(
                path=str(self._path),
                format_version=header.format_version if header else fmt.FORMAT_VERSION,
                created_ns=header.created_ns if header else 0,
                series_count=len(self._series),
                block_count=blocks,
                record_count=self._record_count,
                points=points,
                size_bytes=self._size(),
                min_ts=lower,
                max_ts=upper,
                deleted_points=deleted,
                lock_state=self._lock_state(),
            )

    def _lock_state(self) -> str:
        """Describe our own relationship to the store lock."""
        if self._closed:
            return "unlocked"
        if self._readonly:
            return "reader"
        if self._file_lock is not None and self._file_lock.held:
            return "writer"
        return "unlocked"

    # -- refresh -----------------------------------------------------------

    def refresh(self) -> None:
        """Pick up records appended since the last scan.

        A reader re-maps the file when it grew and replays only the new tail; a
        writer (the only writer) normally finds nothing to do.
        """
        with self._lock:
            self._ensure_open()
            if self._readonly:
                size = self._size()
                if self._mmap is None or len(self._mmap) != size:
                    self._map_readonly(size)
            self._replay_tail()

    # -- verification ------------------------------------------------------

    def verify(self, *, deep: bool = True) -> VerifyReport:
        """Check the file against the index, never raising on damage.

        ``deep`` decodes every block (timestamps, values, declared counts, block
        bounds) and recomputes the live point count.  The report carries
        ``wasted_bytes`` for a tail that could not be parsed, the problems found,
        and the repairs this store already performed (tail truncation).
        """
        with self._lock:
            self._ensure_open()
            self._flush_pending_all()
            if self._readonly:
                # A reader can be looking at a file another process appended to.
                # Re-map and replay the new tail first: verification compares the
                # file against the index, so a stale index would be reported as a
                # point-count mismatch.  Verification reports damage, it never
                # raises because of it.
                size = self._size()
                if self._mmap is None or len(self._mmap) != size:
                    self._map_readonly(size)
                self._replay_tail()
            started = time.perf_counter()
            errors: List[str] = []
            repairs: List[str] = list(self._repairs)
            header_ok = False
            record_count = 0
            block_count = 0
            points = 0
            series_count = 0
            wasted = 0
            size = 0
            try:
                size = self._size()
                try:
                    fmt.unpack_header(self._read_range(0, fmt.FILE_HEADER_SIZE))
                    header_ok = True
                except FormatError as exc:
                    errors.append("header: %s" % exc)
                    raise _Verified() from None
                buffer = self._read_range(0, size)
                records, end, problems = fmt.scan_from(buffer, start=fmt.FILE_HEADER_SIZE)
                errors.extend(problems)
                wasted = max(0, size - end)
                record_count = len(records)
                live: Dict[int, int] = {}
                known: Dict[int, str] = {}
                for record in records:
                    try:
                        if record.rec_type == fmt.RecordType.SERIES:
                            series_id, name, _flags = fmt.unpack_series_payload(
                                bytes(record.payload)
                            )
                            known[series_id] = name
                            live.setdefault(series_id, 0)
                        elif record.rec_type == fmt.RecordType.BLOCK:
                            (
                                series_id,
                                min_ts,
                                max_ts,
                                count,
                                encoded,
                            ) = fmt.unpack_block_payload(bytes(record.payload))
                            block_count += 1
                            if series_id not in known:
                                errors.append(
                                    "block at offset %d references unknown series %d"
                                    % (record.offset, series_id)
                                )
                            if deep:
                                stamps, _values = gorilla.decode_block(bytes(encoded))
                                if len(stamps) != count:
                                    errors.append(
                                        "block at offset %d: declared %d points, "
                                        "decoded %d" % (record.offset, count, len(stamps))
                                    )
                                if stamps and (stamps[0] < min_ts or stamps[-1] > max_ts):
                                    errors.append(
                                        "block at offset %d: timestamps outside the "
                                        "recorded [min, max]" % record.offset
                                    )
                                live[series_id] = live.get(series_id, 0) + len(stamps)
                            else:
                                live[series_id] = live.get(series_id, 0) + count
                        elif record.rec_type == fmt.RecordType.DELETE:
                            series_id, start_ns, end_ns, marked = fmt.unpack_delete_payload(
                                bytes(record.payload)
                            )
                            live[series_id] = live.get(series_id, 0) - marked
                            if start_ns >= end_ns:
                                errors.append(
                                    "delete at offset %d: empty range [%d, %d)"
                                    % (record.offset, start_ns, end_ns)
                                )
                    except FormatError as exc:
                        errors.append("record at offset %d: %s" % (record.offset, exc))
                series_count = len(known)
                points = sum(max(0, value) for value in live.values())
                indexed_points = sum(state.points for state in self._series.values())
                indexed_blocks = sum(len(state.blocks) for state in self._series.values())
                if points != indexed_points:
                    errors.append(
                        "point count mismatch: file %d, index %d" % (points, indexed_points)
                    )
                if series_count != len(self._series):
                    errors.append(
                        "series count mismatch: file %d, index %d"
                        % (series_count, len(self._series))
                    )
                if block_count != indexed_blocks:
                    errors.append(
                        "block count mismatch: file %d, index %d" % (block_count, indexed_blocks)
                    )
                if end < self._end_offset:
                    errors.append(
                        "index extends past the last readable record "
                        "(index end %d, readable end %d)" % (self._end_offset, end)
                    )
                elif end > self._end_offset:
                    repairs.append(
                        "%d byte(s) appended since the last refresh" % (end - self._end_offset)
                    )
            except _Verified:
                pass
            except (OSError, ValueError, MemoryError) as exc:
                errors.append("verification aborted: %s" % exc)
            duration_ms = (time.perf_counter() - started) * 1000.0
            return VerifyReport(
                ok=not errors,
                header_ok=header_ok,
                record_count=record_count,
                series_count=series_count,
                block_count=block_count,
                points=points,
                wasted_bytes=wasted,
                errors=errors,
                repairs=repairs,
                duration_ms=duration_ms,
            )

    # -- compaction --------------------------------------------------------

    def compact(
        self,
        *,
        target: Optional["os.PathLike[str]"] = None,
        drop_empty: bool = True,
    ) -> CompactReport:
        """Rewrite the store as a fresh, fully packed file.

        Every live point of every series is streamed out in first-appearance
        order, tombstoned points are dropped when ``drop_empty`` is true, and the
        result atomically replaces the original with :func:`os.replace`.  The
        store stays usable: the data file is closed, replaced and re-opened, and
        the index is rebuilt from the new file.  The writer lock is held
        throughout, so no other writer can interleave.
        """
        with self._lock:
            self._ensure_writable()
            started = time.perf_counter()
            self.flush()
            before_bytes = self._size()
            records_before = self._record_count
            destination = (
                pathlib.Path(str(self._path) + ".compact")
                if target is None
                else pathlib.Path(os.fspath(target))
            )
            if os.path.abspath(str(destination)) == os.path.abspath(str(self._path)):
                raise GranuleError("compact target is the store itself: %s" % destination)

            payloads: List[Tuple[str, List[Tuple[int, float]]]] = []
            for state in self._series.values():
                merged = list(self._live_points(state))
                if drop_empty and not merged:
                    continue
                payloads.append((state.name, merged))

            written = self._write_compact_file(destination, payloads)
            after_bytes = os.path.getsize(str(destination))

            self._release_data_fd()
            os.replace(str(destination), str(self._path))
            self._fd = os.open(str(self._path), os.O_RDWR | getattr(os, "O_BINARY", 0))
            self._header = fmt.unpack_header(self._read_range(0, fmt.FILE_HEADER_SIZE))
            self._rebuild()
            self._repairs = []
            self._mark_dirty()

            duration_ms = (time.perf_counter() - started) * 1000.0
            return CompactReport(
                before_bytes=before_bytes,
                after_bytes=after_bytes,
                series=written["series"],
                blocks=written["blocks"],
                points=written["points"],
                records_before=records_before,
                records_after=written["records"],
                duration_ms=duration_ms,
                output_path=str(self._path),
            )

    def _live_points(self, state: _SeriesState) -> Iterator[Tuple[int, float]]:
        """Yield the live ``(ts, value)`` points of one series in ascending time."""
        streams = [
            self._iter_block(block, state.tombstones, _I64_MIN, _INF) for block in state.blocks
        ]
        last_ts: Optional[int] = None
        last_value = 0.0
        for stamp, _ordinal, value in heapq.merge(*streams):
            if last_ts == stamp:
                last_value = value
                continue
            if last_ts is not None:
                yield last_ts, last_value
            last_ts = stamp
            last_value = value
        if last_ts is not None:
            yield last_ts, last_value

    def _write_compact_file(
        self,
        destination: pathlib.Path,
        payloads: List[Tuple[str, List[Tuple[int, float]]]],
    ) -> Dict[str, int]:
        """Write a complete new store file, fsync it, and return its counters."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            str(destination),
            os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
            0o644,
        )
        series_count = 0
        block_count = 0
        point_count = 0
        record_count = 0
        offset = 0
        try:
            header = fmt.pack_header(created_ns=time.time_ns(), flags=0, record_count_hint=0)
            _write_all(fd, offset, header)
            offset += len(header)
            frames: List[bytes] = [
                fmt.pack_record(
                    fmt.RecordType.SCHEMA,
                    fmt.pack_schema_payload(block_points=self._block_points),
                )
            ]
            for index, (name, points) in enumerate(payloads, start=1):
                series_count += 1
                frames.append(
                    fmt.pack_record(fmt.RecordType.SERIES, fmt.pack_series_payload(index, name))
                )
                step = self._block_points
                for begin in range(0, len(points), step):
                    chunk = points[begin : begin + step]
                    timestamps = [stamp for stamp, _value in chunk]
                    values = [value for _stamp, value in chunk]
                    encoded = gorilla.encode_block(timestamps, values)
                    frames.append(
                        fmt.pack_record(
                            fmt.RecordType.BLOCK,
                            fmt.pack_block_payload(index, timestamps[0], timestamps[-1], encoded),
                        )
                    )
                    block_count += 1
                    point_count += len(chunk)
            record_count = len(frames)
            body = b"".join(frames)
            _write_all(fd, offset, body)
            offset += len(body)
            commit_end = offset + fmt.RECORD_HEADER_SIZE + fmt.COMMIT_PAYLOAD_SIZE
            commit = fmt.pack_record(
                fmt.RecordType.COMMIT,
                fmt.pack_commit_payload(1, record_count, commit_end),
            )
            _write_all(fd, offset, commit)
            offset += len(commit)
            record_count += 1
            final_header = fmt.pack_header(
                created_ns=time.time_ns(), flags=0, record_count_hint=record_count
            )
            _write_all(fd, 0, final_header)
            os.fsync(fd)
        finally:
            os.close(fd)
        _ = offset
        return {
            "series": series_count,
            "blocks": block_count,
            "points": point_count,
            "records": record_count,
        }

    def _release_data_fd(self) -> None:
        """Close only the data fd (keeping the writer lock) before a replace."""
        if self._mmap is not None:  # pragma: no cover - writers never map
            self._mmap.close()
            self._mmap = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


class _Verified(Exception):
    """Internal sentinel: stop verifying after a header failure."""


# ---------------------------------------------------------------------------
# module helpers
# ---------------------------------------------------------------------------


def _check_block_points(value: int) -> int:
    """Validate a ``block_points`` argument."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise GranuleError("block_points must be an int, got %r" % (value,))
    if not 1 <= value <= MAX_BLOCK_POINTS:
        raise GranuleError("block_points %d outside 1..%d" % (value, MAX_BLOCK_POINTS))
    return int(value)


def _write_all(fd: int, offset: int, data: bytes) -> None:
    """Write ``data`` at ``offset``, looping until every byte is out."""
    os.lseek(fd, offset, os.SEEK_SET)
    written = 0
    total = len(data)
    while written < total:
        count = os.write(fd, data[written:])
        if count <= 0:  # pragma: no cover - os.write raises instead
            raise GranuleError("short write at offset %d" % (offset + written))
        written += count


def _coerce_bound(value: object, name: str) -> int:
    """Coerce a range bound to an int, raising :class:`GranuleError` otherwise."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise GranuleError("%s bound must be an int, got %r" % (name, value))
    if value < _I64_MIN or value > _I64_MAX:
        raise GranuleError("%s bound %d out of int64 range" % (name, value))
    return int(value)


def _validate_points(
    timestamps: Sequence[int], values: Sequence[float]
) -> Tuple[List[int], List[float]]:
    """Validate one append batch and return plain lists.

    Raises :class:`EncodingError` for a length mismatch, a non-integer or
    non-increasing timestamp, an out-of-range timestamp, or a non-finite value.
    """
    if not isinstance(timestamps, Sequence) or not isinstance(values, Sequence):
        raise EncodingError("timestamps and values must both be sequences")
    count = len(timestamps)
    if count != len(values):
        raise EncodingError("timestamp/value length mismatch: %d != %d" % (count, len(values)))
    stamps: List[int] = []
    floats: List[float] = []
    previous: Optional[int] = None
    for index in range(count):
        stamp = timestamps[index]
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            raise EncodingError("timestamp at index %d must be an int, got %r" % (index, stamp))
        if stamp < _I64_MIN or stamp > _I64_MAX:
            raise EncodingError("timestamp %d out of int64 range" % stamp)
        if previous is not None and stamp <= previous:
            raise EncodingError(
                "timestamps must be strictly increasing: %d then %d" % (previous, stamp)
            )
        value = float(values[index])
        if value != value or value == float("inf") or value == float("-inf"):
            raise EncodingError("value at index %d is not finite: %r" % (index, value))
        stamps.append(stamp)
        floats.append(value)
        previous = stamp
    return stamps, floats


def _canonical_series_name(name: object) -> str:
    """Canonicalise a series name, raising :class:`SchemaError` when invalid."""
    if not isinstance(name, str):
        raise SchemaError("series name must be a str, got %r" % type(name).__name__)
    metric, labels = seriesmod.parse_series_name(name)
    return seriesmod.format_series_name(metric, labels)
