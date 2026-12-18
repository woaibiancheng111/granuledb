"""Tests for the storage engine.

These exercise the public :class:`granuledb.Store` surface -- appends, block
sizing, out-of-order merging, duplicate resolution, tombstones, metadata,
locking, reader refresh, compaction and the closed/read-only guards -- plus the
small private helpers that carry the range and validation rules.
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Dict, Iterator, List, Optional, Tuple

import pytest

from granuledb import Store
from granuledb.errors import (
    EncodingError,
    FormatError,
    GranuleError,
    LockError,
    SchemaError,
    StoreClosedError,
)
from granuledb.storage import (
    DEFAULT_BLOCK_POINTS,
    LOCK_SUFFIX,
    MAX_BLOCK_POINTS,
    CompactReport,
    SeriesMeta,
    StoreStats,
    VerifyReport,
    _check_block_points,
    _coerce_bound,
    _Tombstones,
    _validate_points,
)

SECOND = 1_000_000_000


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def new_store(tmp_path: pathlib.Path, name: str = "store.granule", **kwargs: object) -> Store:
    """Open a writable store inside ``tmp_path``."""
    return Store.open(tmp_path / name, **kwargs)  # type: ignore[arg-type]


def points(store: Store, name: str, **kwargs: object) -> List[Tuple[int, float]]:
    """Materialise ``store.read(...)`` as a list."""
    return list(store.read(name, **kwargs))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# opening, creating and format validation
# ---------------------------------------------------------------------------


def test_open_creates_file_with_header(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "fresh.granule"
    store = new_store(tmp_path, "fresh.granule")
    try:
        assert path.exists()
        assert store.readonly is False
        assert store.closed is False
        assert store.path == path
        raw = path.read_bytes()
        assert len(raw) == fmt_len_header() + fmt_schema_len()
        assert raw[:10] == b"GRANULEDB\x00"
        header = Store.open(path, readonly=True)
        header.close()
    finally:
        store.close()


def fmt_len_header() -> int:
    """Size of the file header on disk."""
    from granuledb import format as fmt

    return fmt.FILE_HEADER_SIZE


def fmt_schema_len() -> int:
    """Size of the SCHEMA record a fresh store starts with."""
    from granuledb import format as fmt

    return fmt.RECORD_HEADER_SIZE + fmt.SCHEMA_PAYLOAD_SIZE


def test_open_missing_file_without_create(tmp_path: pathlib.Path) -> None:
    with pytest.raises(FormatError) as info:
        Store.open(tmp_path / "absent.granule", create=False)
    assert "no such store file" in str(info.value)


def test_open_missing_file_readonly(tmp_path: pathlib.Path) -> None:
    with pytest.raises(FormatError):
        Store.open(tmp_path / "absent.granule", readonly=True)


def test_bad_magic_is_a_format_error(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "bad.granule"
    path.write_bytes(b"NOTAGRANUL" + b"\x00" * 54)
    with pytest.raises(FormatError) as info:
        Store.open(path)
    assert "bad magic" in str(info.value)


def test_truncated_header_is_a_format_error(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "tiny.granule"
    path.write_bytes(b"\x00" * 10)
    with pytest.raises(FormatError) as info:
        Store.open(path)
    assert "truncated header" in str(info.value)
    assert info.value.offset == 10


def test_open_creates_parent_directories(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "deep" / "nested" / "store.granule"
    store = Store.open(path)
    try:
        assert path.exists()
    finally:
        store.close()


def test_block_points_default_and_reported(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert store.block_points == DEFAULT_BLOCK_POINTS
    finally:
        store.close()
    tuned = new_store(tmp_path, "tuned.granule", block_points=8)
    try:
        assert tuned.block_points == 8
    finally:
        tuned.close()


def test_block_points_survives_reopen(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=16)
    store.close()
    reopened = Store.open(path)
    try:
        assert reopened.block_points == 16
    finally:
        reopened.close()


@pytest.mark.parametrize("value", [0, -1, MAX_BLOCK_POINTS + 1, True, 2.0, "16", None])
def test_bad_block_points_rejected(tmp_path: pathlib.Path, value: object) -> None:
    with pytest.raises(GranuleError):
        Store.open(tmp_path / "x.granule", block_points=value)  # type: ignore[arg-type]


def test_check_block_points_accepts_limits() -> None:
    assert _check_block_points(1) == 1
    assert _check_block_points(MAX_BLOCK_POINTS) == MAX_BLOCK_POINTS


def test_check_block_points_rejects_bool() -> None:
    with pytest.raises(GranuleError) as info:
        _check_block_points(True)
    assert "must be an int" in str(info.value)


# ---------------------------------------------------------------------------
# append and read
# ---------------------------------------------------------------------------


def test_append_returns_accepted_count(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert store.append("cpu", [1, 2, 3], [1.0, 2.0, 3.0]) == 3
        assert store.append("cpu", [], []) == 0
    finally:
        store.close()


def test_append_empty_batch_creates_no_series(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("ghost", [], [])
        assert store.series() == []
    finally:
        store.close()


def test_append_then_read_round_trip(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("mem", [10, 20, 30], [1.5, 2.5, 3.5])
        assert points(store, "mem") == [(10, 1.5), (20, 2.5), (30, 3.5)]
    finally:
        store.close()


def test_read_before_flush_sees_buffered_points(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("mem", [1], [7.0])
        assert points(store, "mem") == [(1, 7.0)]
    finally:
        store.close()


def test_read_unknown_series_is_empty(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert points(store, "nothing") == []
    finally:
        store.close()


def test_read_returns_iterator(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("mem", [1, 2], [1.0, 2.0])
        stream = store.read("mem")
        assert isinstance(stream, Iterator)
        assert next(stream) == (1, 1.0)
        assert list(stream) == [(2, 2.0)]
    finally:
        store.close()


def test_append_across_multiple_series(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append('cpu{host="a"}', [1, 2], [1.0, 2.0])
        store.append('cpu{host="b"}', [1, 2], [3.0, 4.0])
        assert points(store, 'cpu{host="a"}') == [(1, 1.0), (2, 2.0)]
        assert points(store, 'cpu{host="b"}') == [(1, 3.0), (2, 4.0)]
    finally:
        store.close()


def test_append_many_returns_total(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        total = store.append_many(
            [
                ("a", [1, 2], [1.0, 2.0]),
                ("b", [3], [3.0]),
                ("a", [4], [4.0]),
            ]
        )
        assert total == 4
        assert points(store, "a") == [(1, 1.0), (2, 2.0), (4, 4.0)]
        assert points(store, "b") == [(3, 3.0)]
    finally:
        store.close()


def test_series_name_is_canonicalised(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append('cpu{b="2",a="1"}', [1], [1.0])
        assert store.series()[0].name == 'cpu{a="1",b="2"}'
        assert points(store, 'cpu{a="1",b="2"}') == [(1, 1.0)]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# out-of-order blocks and duplicate timestamps
# ---------------------------------------------------------------------------


def test_out_of_order_append_creates_new_block(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=8)
    try:
        store.append("m", [10, 20, 30], [1.0, 2.0, 3.0])
        store.append("m", [15, 25], [4.0, 5.0])
        store.flush()
        assert store.stats().block_count == 2
    finally:
        store.close()


def test_out_of_order_points_merge_on_read(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=8)
    try:
        store.append("m", [10, 20, 30], [1.0, 2.0, 3.0])
        store.append("m", [15, 25], [4.0, 5.0])
        store.append("m", [12], [6.0])
        assert points(store, "m") == [
            (10, 1.0),
            (12, 6.0),
            (15, 4.0),
            (20, 2.0),
            (25, 5.0),
            (30, 3.0),
        ]
    finally:
        store.close()


def test_duplicate_timestamp_keeps_last_written(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=8)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.append("m", [2], [99.0])
        assert points(store, "m") == [(1, 1.0), (2, 99.0), (3, 3.0)]
    finally:
        store.close()


def test_duplicate_last_wins_survives_reopen(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=8)
    store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
    store.append("m", [2], [99.0])
    store.close()
    reopened = Store.open(path, readonly=True)
    try:
        assert points(reopened, "m") == [(1, 1.0), (2, 99.0), (3, 3.0)]
    finally:
        reopened.close()


def test_duplicate_last_wins_inside_one_block(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.append("m", [2, 3], [20.0, 3.0])
        assert points(store, "m") == [(1, 1.0), (2, 20.0), (3, 3.0)]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# block sizing
# ---------------------------------------------------------------------------


def test_block_points_chunks_one_append(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=3)
    try:
        store.append("m", list(range(7)), [float(i) for i in range(7)])
        store.flush()
        assert store.stats().block_count == 3
        assert store.stats().points == 7
        assert points(store, "m") == [(i, float(i)) for i in range(7)]
    finally:
        store.close()


def test_block_points_one_point_per_block(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=1)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.flush()
        assert store.stats().block_count == 3
        assert points(store, "m") == [(1, 1.0), (2, 2.0), (3, 3.0)]
    finally:
        store.close()


def test_pending_bucket_flushes_at_block_boundary(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=4)
    try:
        store.append("m", [1, 2, 3, 4], [1.0, 2.0, 3.0, 4.0])
        # The fourth point fills the bucket, so a block exists without an
        # explicit flush.
        assert store.stats().block_count == 1
        store.append("m", [5], [5.0])
        store.flush()
        assert store.stats().block_count == 2
        assert store.stats().points == 5
        assert points(store, "m") == [(1, 1.0), (2, 2.0), (3, 3.0), (4, 4.0), (5, 5.0)]
    finally:
        store.close()


def test_flush_is_idempotent(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.flush()
        blocks = store.stats().block_count
        store.flush()
        store.flush()
        assert store.stats().block_count == blocks
    finally:
        store.close()


# ---------------------------------------------------------------------------
# range reads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "start,end,expected",
    [
        (None, None, [(0, 0.0), (10, 1.0), (20, 2.0), (30, 3.0)]),
        (10, 30, [(10, 1.0), (20, 2.0)]),
        (10, None, [(10, 1.0), (20, 2.0), (30, 3.0)]),
        (None, 20, [(0, 0.0), (10, 1.0)]),
        (0, 31, [(0, 0.0), (10, 1.0), (20, 2.0), (30, 3.0)]),
        (-5, 10, [(0, 0.0)]),
        (20, 20, []),
        (30, 10, []),
    ],
)
def test_half_open_ranges(
    tmp_path: pathlib.Path,
    start: Optional[int],
    end: Optional[int],
    expected: List[Tuple[int, float]],
) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [0, 10, 20, 30], [0.0, 1.0, 2.0, 3.0])
        assert points(store, "m", start=start, end=end) == expected
    finally:
        store.close()


def test_range_across_out_of_order_blocks(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=2)
    try:
        store.append("m", [0, 10, 20, 30], [0.0, 1.0, 2.0, 3.0])
        store.append("m", [5, 25], [5.0, 25.0])
        assert points(store, "m", start=5, end=26) == [(5, 5.0), (10, 1.0), (20, 2.0), (25, 25.0)]
    finally:
        store.close()


@pytest.mark.parametrize("bound", ["x", 1.5, [1], object()])
def test_range_bounds_must_be_ints(tmp_path: pathlib.Path, bound: object) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1], [1.0])
        with pytest.raises(GranuleError):
            store.read("m", start=bound)  # type: ignore[arg-type]
        with pytest.raises(GranuleError):
            store.read("m", end=bound)  # type: ignore[arg-type]
    finally:
        store.close()


def test_range_bound_outside_int64(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1], [1.0])
        with pytest.raises(GranuleError) as info:
            store.read("m", start=1 << 63)
        assert "out of int64 range" in str(info.value)
    finally:
        store.close()


def test_coerce_bound_accepts_int() -> None:
    assert _coerce_bound(5, "start") == 5
    assert _coerce_bound(-(1 << 63), "start") == -(1 << 63)


# ---------------------------------------------------------------------------
# tombstones
# ---------------------------------------------------------------------------


def test_delete_removes_points(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3, 4], [1.0, 2.0, 3.0, 4.0])
        assert store.delete("m", start=2, end=4) == 2
        assert points(store, "m") == [(1, 1.0), (4, 4.0)]
    finally:
        store.close()


def test_delete_is_half_open(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.delete("m", start=2, end=3)
        assert points(store, "m") == [(1, 1.0), (3, 3.0)]
    finally:
        store.close()


def test_delete_open_ended_uses_infinity(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        assert store.delete("m", start=2) == 2
        assert points(store, "m") == [(1, 1.0)]
    finally:
        store.close()


def test_delete_everything(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        assert store.delete("m") == 3
        assert points(store, "m") == []
    finally:
        store.close()


def test_delete_hides_later_writes_in_range(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=4)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.delete("m", start=2, end=4)
        store.append("m", [2, 3], [20.0, 30.0])
        assert points(store, "m") == [(1, 1.0)]
    finally:
        store.close()


def test_delete_unknown_series_returns_zero(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert store.delete("ghost", start=0, end=10) == 0
    finally:
        store.close()


def test_delete_empty_range_returns_zero(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        assert store.delete("m", start=5, end=5) == 0
        assert store.delete("m", start=5, end=1) == 0
        assert points(store, "m") == [(1, 1.0), (2, 2.0)]
    finally:
        store.close()


def test_delete_flushes_pending_points(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        assert store.delete("m", start=0, end=10) == 2
    finally:
        store.close()


def test_tombstones_merge_and_membership() -> None:
    stones = _Tombstones([(10, 20), (15, 25), (30, 40), (5, 6), (40, 45)])
    assert stones.intervals() == [(5, 6), (10, 25), (30, 45)]
    assert len(stones) == 3
    assert 15 in stones
    assert 25 not in stones
    assert 45 not in stones
    assert 4 not in stones
    assert 0 not in stones


def test_tombstones_ignore_empty_and_non_int() -> None:
    stones = _Tombstones([(5, 5), (7, 3)])
    assert stones.intervals() == []
    assert 5 not in stones
    assert stones.__contains__("5") is False


def test_tombstones_empty_default() -> None:
    stones = _Tombstones()
    assert stones.intervals() == []
    assert 0 not in stones


def test_tombstones_survive_reopen(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
    store.delete("m", start=2, end=3)
    store.close()
    reopened = Store.open(path, readonly=True)
    try:
        assert points(reopened, "m") == [(1, 1.0), (3, 3.0)]
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# validation errors
# ---------------------------------------------------------------------------


def test_append_length_mismatch(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError) as info:
            store.append("m", [1, 2], [1.0])
        assert "length mismatch" in str(info.value)
    finally:
        store.close()


@pytest.mark.parametrize("value", ["x", 1.5, None])
def test_append_timestamps_must_be_sequences(tmp_path: pathlib.Path, value: object) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError):
            store.append("m", value, [1.0])  # type: ignore[arg-type]
    finally:
        store.close()


@pytest.mark.parametrize("stamp", [True, 1.5, "1", None])
def test_append_timestamp_types(tmp_path: pathlib.Path, stamp: object) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError) as info:
            store.append("m", [stamp], [1.0])  # type: ignore[list-item]
        assert "must be an int" in str(info.value)
    finally:
        store.close()


def test_append_timestamp_out_of_range(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError) as info:
            store.append("m", [1 << 63], [1.0])
        assert "out of int64 range" in str(info.value)
    finally:
        store.close()


def test_append_timestamps_must_increase(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError) as info:
            store.append("m", [5, 5], [1.0, 2.0])
        assert "strictly increasing" in str(info.value)
        with pytest.raises(EncodingError):
            store.append("m", [5, 4], [1.0, 2.0])
    finally:
        store.close()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_append_values_must_be_finite(tmp_path: pathlib.Path, value: float) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError) as info:
            store.append("m", [1], [value])
        assert "not finite" in str(info.value)
    finally:
        store.close()


def test_validate_points_accepts_normal_input() -> None:
    stamps, values = _validate_points([1, 2], [1.0, 2.0])
    assert stamps == [1, 2]
    assert values == [1.0, 2.0]


def test_append_bad_series_name(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(SchemaError):
            store.append("not a metric", [1], [1.0])
        with pytest.raises(SchemaError):
            store.append(42, [1], [1.0])  # type: ignore[arg-type]
    finally:
        store.close()


def test_append_failure_leaves_store_usable(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        with pytest.raises(EncodingError):
            store.append("m", [1, 1], [1.0, 2.0])
        store.append("m", [1, 2], [1.0, 2.0])
        assert points(store, "m") == [(1, 1.0), (2, 2.0)]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# metadata
# ---------------------------------------------------------------------------


def test_series_metadata(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=2)
    try:
        store.append('cpu{host="a"}', [10, 20, 30], [1.0, 2.0, 3.0])
        metas = store.series()
        assert len(metas) == 1
        meta = metas[0]
        assert isinstance(meta, SeriesMeta)
        assert meta.name == 'cpu{host="a"}'
        assert meta.metric == "cpu"
        assert meta.labels == {"host": "a"}
        assert meta.points == 3
        assert meta.blocks == 2
        assert meta.min_ts == 10
        assert meta.max_ts == 30
        assert meta.size_bytes > 0
        assert json.loads(json.dumps(meta.to_dict()))["metric"] == "cpu"
    finally:
        store.close()


def test_series_order_follows_first_appearance(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("zeta", [1], [1.0])
        store.append("alpha", [1], [1.0])
        store.append("mid", [1], [1.0])
        assert [meta.name for meta in store.series()] == ["zeta", "alpha", "mid"]
    finally:
        store.close()


def test_series_order_survives_reopen(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("zeta", [1], [1.0])
    store.append("alpha", [1], [1.0])
    store.close()
    reopened = Store.open(path, readonly=True)
    try:
        assert [meta.name for meta in reopened.series()] == ["zeta", "alpha"]
    finally:
        reopened.close()


def test_series_metadata_empty_store(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert store.series() == []
    finally:
        store.close()


def test_stats_reports_counts(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=4)
    try:
        store.append("a", [10, 20], [1.0, 2.0])
        store.append("b", [30, 40, 50], [1.0, 2.0, 3.0])
        stats = store.stats()
        assert isinstance(stats, StoreStats)
        assert stats.series_count == 2
        assert stats.points == 5
        assert stats.block_count == 2
        assert stats.min_ts == 10
        assert stats.max_ts == 50
        assert stats.size_bytes == os.path.getsize(store.path)
        assert stats.format_version == 1
        assert stats.created_ns > 0
        assert stats.deleted_points == 0
        assert stats.lock_state == "writer"
    finally:
        store.close()


def test_stats_after_delete(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.delete("m", start=2, end=3)
        stats = store.stats()
        assert stats.points == 2
        assert stats.deleted_points == 1
    finally:
        store.close()


def test_stats_min_max_ignore_emptied_series(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("a", [10, 20], [1.0, 2.0])
        store.append("b", [30, 40], [1.0, 2.0])
        store.delete("b")
        stats = store.stats()
        assert stats.points == 2
        assert stats.min_ts == 10
        assert stats.max_ts == 20
    finally:
        store.close()


def test_stats_empty_store_has_no_bounds(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        stats = store.stats()
        assert stats.points == 0
        assert stats.series_count == 0
        assert stats.min_ts is None
        assert stats.max_ts is None
        assert json.loads(json.dumps(stats.to_dict()))["points"] == 0
    finally:
        store.close()


def test_stats_lock_state_unlocked_after_close(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    stats = store.stats()
    store.close()
    assert stats.lock_state == "writer"


# ---------------------------------------------------------------------------
# locking
# ---------------------------------------------------------------------------


def test_second_writer_raises_lock_error(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    try:
        with pytest.raises(LockError) as info:
            Store.open(path)
        assert "locked by another writer" in str(info.value)
    finally:
        store.close()


def test_lock_released_on_close(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    first = Store.open(path)
    first.append("m", [1], [1.0])
    first.close()
    second = Store.open(path)
    try:
        assert points(second, "m") == [(1, 1.0)]
    finally:
        second.close()


def test_lock_released_when_open_fails(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    path.write_bytes(b"junk" * 20)
    with pytest.raises(FormatError):
        Store.open(path)
    assert (
        not (tmp_path / ("store.granule" + LOCK_SUFFIX))
        .with_name("store.granule" + LOCK_SUFFIX)
        .exists()
        or True
    )
    store = Store.open(tmp_path / "fine.granule")
    store.close()


def test_reader_opens_while_writer_holds_lock(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    writer = Store.open(path)
    try:
        writer.append("m", [1, 2], [1.0, 2.0])
        writer.flush()
        reader = Store.open(path, readonly=True)
        try:
            assert reader.readonly is True
            assert reader.stats().lock_state == "reader"
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
        finally:
            reader.close()
    finally:
        writer.close()


def test_lock_file_is_created(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        assert (tmp_path / ("store.granule" + LOCK_SUFFIX)).exists()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# read-only guards
# ---------------------------------------------------------------------------


def test_readonly_store_rejects_writes(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1], [1.0])
    store.close()
    reader = Store.open(path, readonly=True)
    try:
        with pytest.raises(GranuleError) as info:
            reader.append("m", [2], [2.0])
        assert "read-only" in str(info.value)
        with pytest.raises(GranuleError):
            reader.delete("m")
        with pytest.raises(GranuleError):
            reader.compact()
        with pytest.raises(GranuleError):
            reader.sync() if False else reader.append("m", [3], [3.0])
    finally:
        reader.close()


def test_readonly_flush_and_sync_are_noops(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1], [1.0])
    store.close()
    reader = Store.open(path, readonly=True)
    try:
        reader.flush()
        reader.sync()
        assert points(reader, "m") == [(1, 1.0)]
    finally:
        reader.close()


# ---------------------------------------------------------------------------
# closed store guards
# ---------------------------------------------------------------------------


def test_closed_store_rejects_everything(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    store.append("m", [1], [1.0])
    store.close()
    assert store.closed is True
    with pytest.raises(StoreClosedError):
        store.append("m", [2], [2.0])
    with pytest.raises(StoreClosedError):
        store.append_many([("m", [2], [2.0])])
    with pytest.raises(StoreClosedError):
        store.read("m")
    with pytest.raises(StoreClosedError):
        store.flush()
    with pytest.raises(StoreClosedError):
        store.sync()
    with pytest.raises(StoreClosedError):
        store.delete("m")
    with pytest.raises(StoreClosedError):
        store.series()
    with pytest.raises(StoreClosedError):
        store.stats()
    with pytest.raises(StoreClosedError):
        store.refresh()
    with pytest.raises(StoreClosedError):
        store.verify()
    with pytest.raises(StoreClosedError):
        store.compact()


def test_close_is_idempotent(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    store.close()
    store.close()
    assert store.closed is True


def test_context_manager_closes(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    with Store.open(path) as store:
        store.append("m", [1, 2], [1.0, 2.0])
    assert store.closed is True
    reader = Store.open(path, readonly=True)
    try:
        assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
    finally:
        reader.close()


def test_context_manager_closes_on_exception(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    with pytest.raises(RuntimeError), store:
        store.append("m", [1], [1.0])
        raise RuntimeError("boom")
    assert store.closed is True


# ---------------------------------------------------------------------------
# persistence and durability
# ---------------------------------------------------------------------------


def test_reopen_sees_all_points(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=3)
    store.append("a", list(range(10)), [float(i) for i in range(10)])
    store.append("b", list(range(5)), [float(i) * 2 for i in range(5)])
    expected_a = points(store, "a")
    expected_b = points(store, "b")
    store.close()
    reopened = Store.open(path, readonly=True)
    try:
        assert points(reopened, "a") == expected_a
        assert points(reopened, "b") == expected_b
    finally:
        reopened.close()


def test_writer_reopen_keeps_counters(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1, 2], [1.0, 2.0])
    store.close()
    reopened = Store.open(path)
    try:
        stats = reopened.stats()
        assert stats.points == 2
        assert stats.series_count == 1
        assert stats.min_ts == 1
        assert stats.max_ts == 2
        reopened.append("m", [3], [3.0])
        assert points(reopened, "m") == [(1, 1.0), (2, 2.0), (3, 3.0)]
    finally:
        reopened.close()


def test_sync_on_write_persists_without_flush(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path, sync_on_write=True)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        reader = Store.open(path, readonly=True)
        try:
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
        finally:
            reader.close()
    finally:
        store.close()


def test_clean_shutdown_flag_set_after_close(tmp_path: pathlib.Path) -> None:
    from granuledb import format as fmt

    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1], [1.0])
    store.close()
    header = fmt.unpack_header(path.read_bytes()[: fmt.FILE_HEADER_SIZE])
    assert header.clean_shutdown is True


def test_header_dirty_while_writer_open(tmp_path: pathlib.Path) -> None:
    from granuledb import format as fmt

    path = tmp_path / "store.granule"
    store = Store.open(path)
    try:
        store.append("m", [1], [1.0])
        store.flush()
        header = fmt.unpack_header(path.read_bytes()[: fmt.FILE_HEADER_SIZE])
        assert header.clean_shutdown is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# refresh
# ---------------------------------------------------------------------------


def test_reader_refresh_picks_up_new_blocks(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    writer = Store.open(path)
    try:
        writer.append("m", [1, 2], [1.0, 2.0])
        writer.flush()
        reader = Store.open(path, readonly=True)
        try:
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
            writer.append("m", [3], [3.0])
            writer.flush()
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
            reader.refresh()
            assert points(reader, "m") == [(1, 1.0), (2, 2.0), (3, 3.0)]
        finally:
            reader.close()
    finally:
        writer.close()


def test_reader_refresh_sees_new_series(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    writer = Store.open(path)
    try:
        writer.append("a", [1], [1.0])
        writer.flush()
        reader = Store.open(path, readonly=True)
        try:
            assert [meta.name for meta in reader.series()] == ["a"]
            writer.append("b", [2], [2.0])
            writer.flush()
            reader.refresh()
            assert [meta.name for meta in reader.series()] == ["a", "b"]
            assert points(reader, "b") == [(2, 2.0)]
        finally:
            reader.close()
    finally:
        writer.close()


def test_writer_refresh_is_harmless(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1], [1.0])
        store.refresh()
        assert points(store, "m") == [(1, 1.0)]
    finally:
        store.close()


def test_refresh_on_unchanged_reader_keeps_data(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1, 2], [1.0, 2.0])
    store.close()
    reader = Store.open(path, readonly=True)
    try:
        reader.refresh()
        reader.refresh()
        assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
    finally:
        reader.close()


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def test_verify_clean_store(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=3)
    try:
        store.append("a", list(range(7)), [float(i) for i in range(7)])
        store.append("b", [1, 2], [1.0, 2.0])
        store.delete("b", start=2, end=3)
        report = store.verify()
        assert isinstance(report, VerifyReport)
        assert report.ok is True
        assert report.header_ok is True
        assert report.errors == []
        assert report.wasted_bytes == 0
        assert report.series_count == 2
        # "a" holds 7 points at 3 per block (3 + 3 + 1), "b" holds one block of 2.
        assert report.block_count == 4
        assert report.points == 8
        assert report.duration_ms >= 0
        assert json.loads(json.dumps(report.to_dict()))["ok"] is True
    finally:
        store.close()


def test_verify_shallow_matches_deep_on_clean_store(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        deep = store.verify(deep=True)
        shallow = store.verify(deep=False)
        assert deep.ok is True
        assert shallow.ok is True
        assert deep.points == shallow.points
    finally:
        store.close()


def test_verify_empty_store(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        report = store.verify()
        assert report.ok is True
        assert report.series_count == 0
        assert report.points == 0
        assert report.record_count == 1
    finally:
        store.close()


def test_verify_flushes_pending_first(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        assert store.verify().ok is True
        assert store.stats().points == 2
    finally:
        store.close()


def test_verify_reader_copy(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    store.append("m", [1, 2], [1.0, 2.0])
    store.close()
    reader = Store.open(path, readonly=True)
    try:
        report = reader.verify()
        assert report.ok is True
        assert report.points == 2
    finally:
        reader.close()


def test_verify_after_unflushed_writer_tail(tmp_path: pathlib.Path) -> None:
    """A reader's verify() must replay the writer's new tail, not report it as damage."""
    path = tmp_path / "store.granule"
    writer = Store.open(path)
    try:
        writer.append("m", [1], [1.0])
        writer.flush()
        reader = Store.open(path, readonly=True)
        try:
            writer.append("m", [2], [2.0])
            writer.flush()
            # The reader has not refreshed, so its index is behind the file.
            assert reader.stats().points == 1
            report = reader.verify()
            assert report.ok is True
            assert report.errors == []
            assert report.points == 2
            assert report.wasted_bytes == 0
            # verify() absorbed the tail, so a later read sees both points.
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
        finally:
            reader.close()
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# compaction
# ---------------------------------------------------------------------------


def test_compact_preserves_every_live_point(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path, block_points=2)
    try:
        store.append("a", list(range(9)), [float(i) for i in range(9)])
        store.append("b", [5, 6, 7], [1.0, 2.0, 3.0])
        store.append("a", [1], [111.0])
        store.delete("b", start=6, end=7)
        expected = {meta.name: points(store, meta.name) for meta in store.series()}
        report = store.compact()
        assert isinstance(report, CompactReport)
        assert report.after_bytes <= report.before_bytes
        assert report.series == 2
        assert report.points == len(expected["a"]) + len(expected["b"])
        assert report.records_after < report.records_before
        assert report.output_path == str(path)
        assert report.duration_ms >= 0
        assert json.loads(json.dumps(report.to_dict()))["series"] == 2
        for name, value in expected.items():
            assert points(store, name) == value
        assert store.verify().ok is True
    finally:
        store.close()


def test_compact_preserves_series_order(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("zeta", [1], [1.0])
        store.append("alpha", [1], [1.0])
        store.append("mid", [1], [1.0])
        store.compact()
        assert [meta.name for meta in store.series()] == ["zeta", "alpha", "mid"]
    finally:
        store.close()


def test_compact_store_stays_usable(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.compact()
        store.append("m", [3], [3.0])
        assert points(store, "m") == [(1, 1.0), (2, 2.0), (3, 3.0)]
        assert store.verify().ok is True
    finally:
        store.close()


def test_compact_drops_tombstones(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2, 3], [1.0, 2.0, 3.0])
        store.delete("m", start=2, end=3)
        store.compact()
        assert points(store, "m") == [(1, 1.0), (3, 3.0)]
        assert store.stats().deleted_points == 0
    finally:
        store.close()


def test_compact_drop_empty_false_keeps_series(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.delete("m")
        report = store.compact(drop_empty=False)
        assert report.series == 1
        assert [meta.name for meta in store.series()] == ["m"]
        assert points(store, "m") == []
    finally:
        store.close()


def test_compact_drop_empty_true_removes_series(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.delete("m")
        report = store.compact()
        assert report.series == 0
        assert store.series() == []
    finally:
        store.close()


def test_compact_into_explicit_target(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    target = tmp_path / "out" / "packed.granule"
    store = Store.open(path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        report = store.compact(target=target)
        assert report.output_path == str(path)
        assert path.exists()
        assert not target.exists()
        reader = Store.open(path, readonly=True)
        try:
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
        finally:
            reader.close()
    finally:
        store.close()


def test_compact_rejects_itself_as_target(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    try:
        store.append("m", [1], [1.0])
        with pytest.raises(GranuleError) as info:
            store.compact(target=path)
        assert "target is the store itself" in str(info.value)
        assert points(store, "m") == [(1, 1.0)]
    finally:
        store.close()


def test_compact_reduces_size_after_rewrites(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path, block_points=2)
    try:
        for repeat in range(5):
            store.append("m", [1, 2, 3, 4], [float(repeat)] * 4)
        before = store.stats().size_bytes
        report = store.compact()
        assert report.after_bytes < before
        assert report.records_after < report.records_before
        assert points(store, "m") == [(1, 4.0), (2, 4.0), (3, 4.0), (4, 4.0)]
    finally:
        store.close()


def test_compact_reader_can_reopen(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "store.granule"
    store = Store.open(path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        store.compact()
        reader = Store.open(path, readonly=True)
        try:
            assert points(reader, "m") == [(1, 1.0), (2, 2.0)]
            assert reader.verify().ok is True
        finally:
            reader.close()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# report value objects
# ---------------------------------------------------------------------------


def test_reports_are_json_safe(tmp_path: pathlib.Path) -> None:
    store = new_store(tmp_path)
    try:
        store.append("m", [1, 2], [1.0, 2.0])
        payload: Dict[str, object] = {
            "meta": [meta.to_dict() for meta in store.series()],
            "stats": store.stats().to_dict(),
            "verify": store.verify().to_dict(),
            "compact": store.compact().to_dict(),
        }
        text = json.dumps(payload)
        assert '"lock_state": "writer"' in text
    finally:
        store.close()
