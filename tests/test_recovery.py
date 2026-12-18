"""Crash-recovery tests: every truncation of a real store must stay readable.

The engine promises (``docs/CONTRACT.md`` §4) that a writer interrupted half
way through a record leaves a file that still opens, still reads, and reports
the loss instead of raising.  These tests take that promise literally: they
build a store with several series and several blocks, then cut the file at a
large sample of byte offsets and check the three observable consequences.

* ``Store.open`` never raises for a read-only open.
* ``read`` never raises, and the number of surviving points never exceeds the
  full-file count and never *drops* as more bytes are available.
* ``verify`` reports ``ok`` exactly when the prefix ends on a record boundary,
  that is, exactly when no byte of a real record was lost.
"""

from __future__ import annotations

import os
import pathlib
import struct
from typing import Dict, List, Set, Tuple

import pytest

from granuledb import Store
from granuledb import format as fmt
from granuledb.errors import CorruptionError, FormatError, LockError
from granuledb.storage import LOCK_SUFFIX

SERIES = ("alpha", 'beta{host="a"}', "gamma")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def build_store(tmp_path: pathlib.Path, *, block_points: int = 8) -> pathlib.Path:
    """Create a closed store with three series and several blocks.

    No DELETE record is written: a tombstone that is lost in a truncation
    legitimately resurrects the points it would have hidden, so monotonicity of
    the surviving count is only a property of append-only files.  Deletions get
    their own test below.
    """
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=block_points)
    try:
        for index, name in enumerate(SERIES):
            base = 1_000 * (index + 1)
            timestamps = [base + step * 10 for step in range(30)]
            values = [float(index) + step * 0.5 for step in range(30)]
            store.append(name, timestamps, values)
        store.flush()
    finally:
        store.close()
    return path


def every_series_points(path: pathlib.Path) -> int:
    """Count surviving points by reading every series of a (possibly torn) file."""
    store = Store.open(path, readonly=True)
    try:
        total = 0
        for name in store.series():
            total += sum(1 for _ in store.read(name.name))
        return total
    finally:
        store.close()


def record_boundaries(raw: bytes) -> Set[int]:
    """Return every byte offset that ends on a record boundary, including 64."""
    records, _end, problems = fmt.scan_records(raw)
    assert problems == [], problems
    boundaries = {fmt.FILE_HEADER_SIZE}
    for record in records:
        boundaries.add(record.offset + fmt.RECORD_HEADER_SIZE + record.payload_len)
    return boundaries


def truncation_offsets(total: int) -> List[int]:
    """Record-area offsets: every byte up to 4096, then fixed strides to the end.

    Cuts inside the 64 byte header are a separate case: they are a documented
    ``FormatError`` on open (see ``test_header_truncations_are_reported_not_raised``),
    so the sweep starts at the first byte of the record area.
    """
    offsets = list(range(fmt.FILE_HEADER_SIZE, min(total, 4096) + 1))
    offsets.extend(range(4096, total + 1, 13))
    if total not in offsets:
        offsets.append(total)
    return sorted(set(offsets))


def write_prefix(directory: pathlib.Path, raw: bytes, length: int) -> pathlib.Path:
    """Write the first ``length`` bytes of ``raw`` to a fresh file."""
    target = directory / ("cut-%05d.granule" % length)
    target.write_bytes(raw[:length])
    return target


@pytest.fixture(scope="module")
def full_store(tmp_path_factory: pytest.TempPathFactory) -> Tuple[pathlib.Path, bytes, int]:
    """A closed store plus its raw bytes and its full point count."""
    directory = tmp_path_factory.mktemp("recovery")
    path = build_store(directory)
    raw = path.read_bytes()
    return path, raw, every_series_points(path)


# ---------------------------------------------------------------------------
# open / read / verify never raise on a truncated file
# ---------------------------------------------------------------------------


def test_full_file_is_healthy(full_store: Tuple[pathlib.Path, bytes, int]) -> None:
    path, raw, total = full_store
    assert len(raw) > fmt.FILE_HEADER_SIZE
    assert total == 30 * 3
    report = Store.open(path, readonly=True).verify()
    assert report.ok is True
    assert report.header_ok is True
    assert report.errors == []
    assert report.wasted_bytes == 0
    assert report.points == total


def test_a_lost_tombstone_resurrects_its_points(tmp_path: pathlib.Path) -> None:
    """A DELETE that did not survive a cut leaves the points it would hide.

    This follows from "the survivor set is whatever the recovered records
    describe": a tombstone is a record like any other, so losing it brings the
    hidden points back rather than losing data.
    """
    path = tmp_path / "with-delete.granule"
    store = Store.open(path, block_points=8)
    try:
        store.append("alpha", [1_000 + step * 10 for step in range(30)], [1.0] * 30)
        store.delete("alpha", start=1_000, end=1_020)
    finally:
        store.close()
    assert every_series_points(path) == 28

    raw = path.read_bytes()
    records, end, problems = fmt.scan_records(raw)
    assert problems == []
    assert end == len(raw)
    # ``close()`` appends a COMMIT, so the DELETE is not simply the last record.
    delete = next(r for r in records if r.rec_type == fmt.RecordType.DELETE)
    assert delete.rec_type == fmt.RecordType.DELETE
    # Cut exactly at the start of the DELETE record: every BLOCK survives.
    cut = write_prefix(tmp_path, raw, delete.offset)
    assert every_series_points(cut) == 30
    report = Store.open(cut, readonly=True).verify()
    assert report.ok is True
    assert report.points == 30


def test_every_truncation_opens_and_reads(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """No truncation offset may raise from open, read, stats, series or verify."""
    _path, raw, total = full_store
    previous = 0
    for length in truncation_offsets(len(raw)):
        cut = write_prefix(tmp_path, raw, length)
        store = Store.open(cut, readonly=True)
        try:
            surviving = 0
            for name in store.series():
                surviving += sum(1 for _ in store.read(name.name))
            report = store.verify()
            stats = store.stats()
        finally:
            store.close()
        # More bytes can only add points, so the sequence is non-decreasing and
        # never exceeds the intact file.
        assert surviving >= previous, (length, surviving, previous)
        assert surviving <= total, (length, surviving, total)
        assert stats.points >= 0
        # verify() reports, it never raises.
        assert isinstance(report.errors, list)
        assert isinstance(report.ok, bool)
        previous = surviving


def test_verify_ok_marks_exactly_the_record_boundaries(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """``verify().ok`` is true exactly when no byte of a real record was lost."""
    _path, raw, _total = full_store
    boundaries = record_boundaries(raw)
    assert len(boundaries) >= 4
    for length in truncation_offsets(len(raw)):
        cut = write_prefix(tmp_path, raw, length)
        report = Store.open(cut, readonly=True).verify()
        expected = length in boundaries
        assert report.ok is expected, (length, report.ok, expected, report.errors)
        if expected:
            assert report.errors == []
            assert report.wasted_bytes == 0
        else:
            assert report.errors, length
            assert report.wasted_bytes > 0, length


def test_header_truncations_are_reported_not_raised(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A cut inside the 64 byte header is a clean error on open, not a crash."""
    _path, raw, _total = full_store
    for length in range(0, fmt.FILE_HEADER_SIZE):
        cut = write_prefix(tmp_path, raw, length)
        with pytest.raises(FormatError) as caught:
            Store.open(cut, readonly=True)
        assert caught.value.offset == length
        assert "no such store file" in str(caught.value) or "truncated header" in str(caught.value)


def test_bad_magic_is_rejected(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    damaged = bytearray(raw)
    damaged[0:10] = b"NOTAGRANUL"
    path = tmp_path / "bad-magic.granule"
    path.write_bytes(bytes(damaged))
    with pytest.raises(FormatError) as caught:
        Store.open(path, readonly=True)
    assert caught.value.offset == 0
    assert "magic" in str(caught.value)


def test_corrupt_header_crc_is_rejected(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    damaged = bytearray(raw)
    damaged[fmt.HEADER_CRC_OFFSET] ^= 0xFF
    path = tmp_path / "bad-header-crc.granule"
    path.write_bytes(bytes(damaged))
    with pytest.raises(FormatError) as caught:
        Store.open(path, readonly=True)
    assert caught.value.offset == fmt.HEADER_CRC_OFFSET
    assert "checksum" in str(caught.value).lower()


# ---------------------------------------------------------------------------
# recovery on a writable open
# ---------------------------------------------------------------------------


def test_writable_open_truncates_the_torn_tail(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """The next writer must physically drop the torn bytes, and say so."""
    _path, raw, _total = full_store
    boundaries = sorted(record_boundaries(raw))
    # Cut inside the last record: it must be dropped, not half-kept.
    torn = boundaries[-1] - 5
    cut = write_prefix(tmp_path, raw, torn)
    store = Store.open(cut)
    try:
        assert store.stats().lock_state == "writer"
        report = store.verify()
        assert report.repairs, report
        assert any("torn tail" in note for note in report.repairs), report.repairs
        assert os.path.getsize(cut) == store.stats().size_bytes
    finally:
        store.close()
    assert os.path.getsize(cut) == boundaries[-1]


def test_recovery_disabled_raises_corruption_error(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    boundaries = sorted(record_boundaries(raw))
    torn = boundaries[-1] - 5
    cut = write_prefix(tmp_path, raw, torn)
    with pytest.raises(CorruptionError) as caught:
        Store.open(cut, allow_recovery=False)
    assert "torn tail" in str(caught.value)
    assert "recovery is disabled" in str(caught.value)
    # The refused open must not have modified the file.
    assert os.path.getsize(cut) == torn


def test_truncated_store_stays_appendable(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """After recovery the file is a normal store again: append, read, verify."""
    _path, raw, _total = full_store
    boundaries = sorted(record_boundaries(raw))
    cut = write_prefix(tmp_path, raw, boundaries[-1] - 5)
    store = Store.open(cut)
    try:
        before = sum(1 for _ in store.read("gamma"))
        store.append("gamma", [90_000], [1.25])
        store.flush()
        after = list(store.read("gamma"))
        assert len(after) == before + 1
        assert after[-1] == (90_000, 1.25)
        assert store.verify().ok is True
    finally:
        store.close()
    reopened = Store.open(cut, readonly=True)
    try:
        assert list(reopened.read("gamma"))[-1] == (90_000, 1.25)
        assert reopened.verify().ok is True
    finally:
        reopened.close()


def test_surviving_points_are_a_prefix_of_the_intact_file(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A cut keeps a prefix of each series, never a reordered or invented value.

    The reference store here has no tombstone, because a DELETE that did not
    survive the cut legitimately resurrects the points it would have hidden;
    the prefix property is about blocks, not about deletes.
    """
    plain = tmp_path / "plain.granule"
    build = Store.open(plain, block_points=8)
    try:
        for index, name in enumerate(SERIES):
            base = 1_000 * (index + 1)
            build.append(
                name,
                [base + step * 10 for step in range(30)],
                [float(index) + step * 0.5 for step in range(30)],
            )
    finally:
        build.close()
    raw = plain.read_bytes()
    reference: Dict[str, List[Tuple[int, float]]] = {}
    reader = Store.open(plain, readonly=True)
    try:
        for name in SERIES:
            reference[name] = list(reader.read(name))
    finally:
        reader.close()
    boundaries = sorted(record_boundaries(raw))
    for length in boundaries[2:8]:
        cut = write_prefix(tmp_path, raw, length)
        store = Store.open(cut, readonly=True)
        try:
            for name in SERIES:
                got = list(store.read(name))
                assert got == reference[name][: len(got)], (length, name)
        finally:
            store.close()


# ---------------------------------------------------------------------------
# damage that is not a truncation
# ---------------------------------------------------------------------------


def test_checksum_damage_is_reported(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A flipped payload byte inside a record is reported, not raised."""
    _path, raw, _total = full_store
    records, _end, problems = fmt.scan_records(raw)
    assert problems == []
    block = next(r for r in records if r.rec_type == fmt.RecordType.BLOCK)
    damaged = bytearray(raw)
    # Flip a byte inside the payload but away from the frame header.
    damaged[block.offset + fmt.RECORD_HEADER_SIZE + 8] ^= 0x01
    path = tmp_path / "bad-payload.granule"
    path.write_bytes(bytes(damaged))
    store = Store.open(path, readonly=True)
    try:
        report = store.verify()
        assert report.ok is False
        assert any("checksum" in error.lower() for error in report.errors), report.errors
        # Reads must not explode either; whatever survives is consistent.
        for name in store.series():
            list(store.read(name.name))
    finally:
        store.close()


def test_record_magic_damage_is_reported(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    records, _end, problems = fmt.scan_records(raw)
    assert problems == []
    target = records[1]
    damaged = bytearray(raw)
    damaged[target.offset : target.offset + 4] = b"XXXX"
    path = tmp_path / "bad-record-magic.granule"
    path.write_bytes(bytes(damaged))
    report = Store.open(path, readonly=True).verify()
    assert report.ok is False
    assert any("magic" in error for error in report.errors), report.errors


def test_unknown_record_type_is_reported(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    records, _end, problems = fmt.scan_records(raw)
    assert problems == []
    target = records[1]
    damaged = bytearray(raw)
    damaged[target.offset + 4] = 0x7F
    path = tmp_path / "unknown-type.granule"
    path.write_bytes(bytes(damaged))
    report = Store.open(path, readonly=True).verify()
    assert report.ok is False
    assert any("unknown record type" in error for error in report.errors), report.errors


def test_absurd_payload_length_is_reported(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    records, _end, problems = fmt.scan_records(raw)
    assert problems == []
    target = records[1]
    damaged = bytearray(raw)
    # payload_len lives at frame offset 6, right after magic/type/flags.
    damaged[target.offset + 6 : target.offset + 10] = ((1 << 30) + 1).to_bytes(4, "little")
    path = tmp_path / "absurd-length.granule"
    path.write_bytes(bytes(damaged))
    report = Store.open(path, readonly=True).verify()
    assert report.ok is False
    assert any("implausible payload length" in error for error in report.errors), report.errors


def test_deep_verification_catches_a_lieing_block_count(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A block whose declared count disagrees with its encoded payload is caught.

    The tampering is done on the raw payload, because ``pack_block_payload``
    derives ``count`` from the encoded header and would silently repair it.
    Lowering the declared count by one still decodes cleanly, so the mismatch is
    reported as a count error rather than as a damaged bit stream.
    """
    _path, raw, _total = full_store
    records, _end, problems = fmt.scan_records(raw)
    assert problems == []
    block = next(r for r in records if r.rec_type == fmt.RecordType.BLOCK)
    (
        series_id,
        min_ts,
        max_ts,
        count,
        encoded,
    ) = fmt.unpack_block_payload(bytes(block.payload))
    assert count >= 2
    tampered_payload = bytearray(block.payload)
    # ``count`` sits right after id/min/max in the payload: 8 + 8 + 8 bytes.
    struct.pack_into("<I", tampered_payload, 24, count - 1)
    frame = fmt.pack_record(fmt.RecordType.BLOCK, bytes(tampered_payload))
    damaged = raw[: block.offset] + frame + raw[block.offset + len(frame) :]
    path = tmp_path / "lieing-count.granule"
    path.write_bytes(damaged)
    store = Store.open(path, readonly=True)
    try:
        report = store.verify(deep=True)
        assert report.ok is False
        assert any("declared" in error for error in report.errors), report.errors
        shallow = store.verify(deep=False)
        # A shallow pass trusts the declared count, so it cannot see this damage.
        assert shallow.ok is True
    finally:
        store.close()


# ---------------------------------------------------------------------------
# locking interleavings that matter for crash safety
# ---------------------------------------------------------------------------


def test_recovered_file_drops_the_stale_lock(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A lock file left behind by a dead writer must not block recovery."""
    _path, raw, _total = full_store
    cut = write_prefix(tmp_path, raw, len(raw) - 3)
    lock_path = pathlib.Path(str(cut) + LOCK_SUFFIX)
    lock_path.write_bytes(b"\x00")
    store = Store.open(cut)
    try:
        assert store.stats().lock_state == "writer"
        # Recovery already truncated the torn bytes, so the file is intact again
        # and the loss shows up as a repair note, not as an error.
        report = store.verify()
        assert report.ok is True
        assert any("torn tail" in note for note in report.repairs), report.repairs
    finally:
        store.close()


def test_second_writer_on_a_truncated_copy_raises_lock_error(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    _path, raw, _total = full_store
    cut = write_prefix(tmp_path, raw, len(raw) - 3)
    first = Store.open(cut)
    try:
        with pytest.raises(LockError):
            Store.open(cut)
    finally:
        first.close()
    second = Store.open(cut)
    try:
        assert second.stats().lock_state == "writer"
    finally:
        second.close()


def test_empty_file_is_created_on_writable_open(tmp_path: pathlib.Path) -> None:
    """A zero byte file is a new store, not a corruption case."""
    path = tmp_path / "empty.granule"
    path.write_bytes(b"")
    store = Store.open(path)
    try:
        assert store.stats().series_count == 0
        assert store.stats().points == 0
        store.append("m", [1], [1.0])
        assert store.verify().ok is True
    finally:
        store.close()
    assert os.path.getsize(path) > fmt.FILE_HEADER_SIZE


def test_compact_after_recovery_is_clean(
    tmp_path: pathlib.Path, full_store: Tuple[pathlib.Path, bytes, int]
) -> None:
    """A recovered store compacts into a file with no wasted bytes."""
    _path, raw, _total = full_store
    boundaries = sorted(record_boundaries(raw))
    cut = write_prefix(tmp_path, raw, boundaries[-1] - 5)
    store = Store.open(cut)
    try:
        before = store.stats().points
        report = store.compact()
        assert report.points >= 0
        after = store.stats().points
        assert after == before
        verified = store.verify()
        assert verified.ok is True
        assert verified.wasted_bytes == 0
        assert verified.repairs == []
    finally:
        store.close()
    reopening = Store.open(cut, readonly=True)
    try:
        assert reopening.verify().ok is True
    finally:
        reopening.close()


# ---------------------------------------------------------------------------
# damaged records: ``verify`` reports, it never raises
# ---------------------------------------------------------------------------


def build_raw_store(
    directory: pathlib.Path,
    records: List[Tuple[int, bytes]],
    *,
    name: str = "raw.granule",
) -> pathlib.Path:
    """Write a store file from explicit ``(record_type, payload)`` pairs.

    Going through :mod:`granuledb.format` directly is the only way to produce
    records a correct writer would never emit, such as a BLOCK for a series
    that does not exist.
    """
    body = bytearray(fmt.pack_header(created_ns=1, flags=0, record_count_hint=len(records)))
    body += fmt.pack_record(int(fmt.RecordType.SCHEMA), fmt.pack_schema_payload(block_points=8))
    for rec_type, payload in records:
        body += fmt.pack_record(rec_type, payload)
    path = directory / name
    path.write_bytes(bytes(body))
    return path


def raw_block_payload(
    series_id: int, min_ts: int, max_ts: int, count: int, encoded: bytes
) -> bytes:
    """A BLOCK payload carrying a declared ``count`` the block itself denies."""
    return struct.pack("<QqqII", series_id, min_ts, max_ts, count, len(encoded)) + encoded


def test_block_for_an_unknown_series_is_reported(tmp_path: pathlib.Path) -> None:
    """A BLOCK whose series id was never declared fails verification, not open."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([1, 2, 3], [1.0, 2.0, 3.0])
    path = build_raw_store(
        tmp_path,
        [(int(fmt.RecordType.BLOCK), fmt.pack_block_payload(99, 1, 3, encoded))],
    )
    store = Store.open(path, readonly=True)
    try:
        report = store.verify(deep=True)
        assert report.ok is False
        assert any("unknown series 99" in error for error in report.errors), report.errors
    finally:
        store.close()


def test_empty_delete_range_is_reported(tmp_path: pathlib.Path) -> None:
    """A DELETE whose range is empty cannot hide anything and is flagged."""
    path = build_raw_store(
        tmp_path,
        [
            (int(fmt.RecordType.SERIES), fmt.pack_series_payload(1, "m")),
            (int(fmt.RecordType.DELETE), fmt.pack_delete_payload(1, 10, 10, 0)),
        ],
    )
    store = Store.open(path, readonly=True)
    try:
        report = store.verify()
        assert report.ok is False
        assert any("empty range" in error for error in report.errors), report.errors
    finally:
        store.close()


def test_undecodable_block_payload_is_reported(tmp_path: pathlib.Path) -> None:
    """A BLOCK whose encoded bytes cannot be decoded is an error, not a crash."""
    path = build_raw_store(
        tmp_path,
        [
            (int(fmt.RecordType.SERIES), fmt.pack_series_payload(1, "m")),
            (int(fmt.RecordType.BLOCK), raw_block_payload(1, 1, 1, 1, b"\x01\x02")),
        ],
    )
    store = Store.open(path, readonly=True)
    try:
        report = store.verify(deep=True)
        assert report.ok is False
        assert any("record at offset" in error for error in report.errors), report.errors
    finally:
        store.close()


def test_block_timestamps_outside_the_recorded_bounds_are_reported(
    tmp_path: pathlib.Path,
) -> None:
    """The recorded ``[min, max]`` must agree with the decoded timestamps."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([100, 200], [1.0, 2.0])
    path = build_raw_store(
        tmp_path,
        [
            (int(fmt.RecordType.SERIES), fmt.pack_series_payload(1, "m")),
            (int(fmt.RecordType.BLOCK), raw_block_payload(1, 0, 5, 2, encoded)),
        ],
    )
    store = Store.open(path, readonly=True)
    try:
        report = store.verify(deep=True)
        assert report.ok is False
        assert any("outside the recorded" in error for error in report.errors), report.errors
    finally:
        store.close()


def test_declared_count_mismatch_needs_deep_verification(tmp_path: pathlib.Path) -> None:
    """Only a deep pass decodes blocks, so only it can catch a lying count."""
    from granuledb import gorilla

    encoded = gorilla.encode_block([100, 200], [1.0, 2.0])
    path = build_raw_store(
        tmp_path,
        [
            (int(fmt.RecordType.SERIES), fmt.pack_series_payload(1, "m")),
            (int(fmt.RecordType.BLOCK), raw_block_payload(1, 100, 200, 3, encoded)),
        ],
    )
    store = Store.open(path, readonly=True)
    try:
        deep = store.verify(deep=True)
        assert deep.ok is False
        assert any("declared 3 points, decoded 2" in error for error in deep.errors), deep.errors
        shallow = store.verify(deep=False)
        assert shallow.ok is True
    finally:
        store.close()


def test_header_damage_after_open_reports_instead_of_raising(tmp_path: pathlib.Path) -> None:
    """A header that rots under an open store is reported, not raised."""
    path = build_store(tmp_path)
    store = Store.open(path)
    try:
        damaged = bytearray(path.read_bytes())
        damaged[fmt.HEADER_CRC_OFFSET] ^= 0xFF
        path.write_bytes(bytes(damaged))
        report = store.verify()
        assert report.ok is False
        assert report.header_ok is False
        assert any(error.startswith("header:") for error in report.errors), report.errors
    finally:
        store.close()


def test_records_appended_behind_the_index_are_reported(tmp_path: pathlib.Path) -> None:
    """A writer that has not replayed the tail sees fewer records than the file."""
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=8)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.flush()
        extra = fmt.pack_record(int(fmt.RecordType.SERIES), fmt.pack_series_payload(2, "zzz"))
        with open(path, "ab") as handle:
            handle.write(extra)
        report = store.verify(deep=False)
        assert report.ok is False
        assert any("series count mismatch" in error for error in report.errors), report.errors
        assert any("appended since the last refresh" in note for note in report.repairs), (
            report.repairs
        )
    finally:
        store.close()


def test_index_past_the_readable_end_is_reported(tmp_path: pathlib.Path) -> None:
    """A file shorter than the index claims is reported, not raised."""
    path = build_store(tmp_path)
    store = Store.open(path, block_points=8)
    try:
        assert store.stats().points == 90
        raw = path.read_bytes()
        cut = len(raw) - 20
        path.write_bytes(raw[:cut])
        report = store.verify(deep=False)
        assert report.ok is False
        assert any(
            "index extends past the last readable record" in error for error in report.errors
        ), report.errors
    finally:
        store.close()
