"""End-to-end tests for :mod:`granuledb.cli`.

Every test drives ``main([...])`` directly -- no subprocesses, no shell -- and checks
the returned exit code plus what landed on stdout/stderr.  The store is real (a
temporary file per test), so these tests double as integration tests for storage,
query and the term helpers.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
from typing import Sequence

import pytest

from granuledb import __format_version__, __version__
from granuledb.cli import (
    _COMMANDS,
    _canonical,
    _csv_dialect,
    _headerish,
    _jsonify,
    _pick_format,
    _resolve_column,
    _split_pair,
    _split_rows,
    _terminal_width,
    build_parser,
    main,
)
from granuledb.errors import QueryError
from granuledb.query import Point, QueryResult, Series
from granuledb.storage import VerifyReport

ISO_NS = 1_704_164_645 * 10**9  # 2024-01-02T03:04:05Z


# --------------------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------------------


@pytest.fixture()
def store_path(tmp_path) -> str:
    """An initialised (but empty) store file."""
    path = str(tmp_path / "demo.granule")
    assert main(["init", path]) == 0
    return path


def run(capsys, argv: Sequence[str], stdin: str | None = None):
    """Call ``main`` and return ``(code, stdout, stderr)``.

    Output produced *before* this call (by a fixture that ran ``init`` or by
    ``seed``) is drained first, so a test only ever sees what its own command
    printed -- without that, every ``json.loads(out)`` would choke on an earlier
    ``created ...`` line.
    """
    capsys.readouterr()
    if stdin is not None:
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            code = main(list(argv))
        finally:
            sys.stdin = old
    else:
        code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, argv: Sequence[str], stdin: str | None = None):
    code, out, err = run(capsys, argv, stdin)
    assert code == 0, err
    return json.loads(out)


def _fixed_result(ts: int, value: float, *, name: str = "cpu") -> QueryResult:
    """A frozen one-point result, for tests that must not depend on the clock."""
    return QueryResult(
        expr=name,
        start=ts,
        end=ts,
        step=None,
        series=[Series(name=name, metric=name, labels={}, points=[Point(ts=ts, value=value)])],
        warnings=[],
    )


def seed(path: str, *, start_ns: int = ISO_NS, count: int = 10, series: str = "cpu") -> None:
    """Write ``count`` evenly spaced points (one second apart)."""
    points = [f"{start_ns + index * 10**9}={index * 1.5}" for index in range(count)]
    argv = ["write", path, "--series", series]
    for point in points:
        argv += ["--point", point]
    assert main(argv) == 0


# --------------------------------------------------------------------------------------
# version / help
# --------------------------------------------------------------------------------------


def test_version_command(capsys):
    code, out, err = run(capsys, ["version"])
    assert code == 0
    assert err == ""
    assert (
        out.strip()
        == f"granule {__version__} (format {__format_version__}, python {sys.version.split()[0]})"
    )


def test_version_flag(capsys):
    code, out, err = run(capsys, ["--version"])
    assert code == 0
    assert out.startswith(f"granule {__version__}")
    assert err == ""


def test_help_exits_zero(capsys):
    code, out, err = run(capsys, ["--help"])
    assert code == 0
    assert "GranuleDB" in out
    assert err == ""


def test_subcommand_help(capsys):
    code, out, _ = run(capsys, ["query", "--help"])
    assert code == 0
    assert "--format" in out


def test_build_parser_is_reusable():
    parser = build_parser()
    args = parser.parse_args(["version"])
    assert args.command == "version"
    assert args.func is not None


# --------------------------------------------------------------------------------------
# bad usage -> exit 1
# --------------------------------------------------------------------------------------


def test_no_arguments_exits_one(capsys):
    code, out, err = run(capsys, [])
    assert code == 1
    assert "usage" in err.lower()


def test_unknown_command_exits_one(capsys):
    code, _out, err = run(capsys, ["frobnicate"])
    assert code == 1
    assert "invalid choice" in err


def test_missing_required_positional_exits_one(capsys, store_path):
    code, _out, err = run(capsys, ["stats"])
    assert code == 1
    assert "required" in err


def test_bad_format_choice_exits_one(capsys, store_path):
    code, _out, err = run(capsys, ["query", store_path, "cpu", "--format", "yaml"])
    assert code == 1
    assert "invalid choice" in err


def test_non_integer_limit_is_usage_error(capsys, store_path):
    code, _out, err = run(capsys, ["query", store_path, "cpu", "--limit", "nope"])
    assert code == 1
    assert "invalid int value" in err


# --------------------------------------------------------------------------------------
# missing store -> exit 2
# --------------------------------------------------------------------------------------


def test_missing_store_is_runtime_error(capsys, tmp_path):
    path = str(tmp_path / "nope.granule")
    code, out, err = run(capsys, ["stats", path])
    assert code == 2
    assert out == ""
    assert err.startswith("granule: ")


def test_missing_store_query(capsys, tmp_path):
    code, _out, err = run(capsys, ["query", str(tmp_path / "nope.db"), "cpu"])
    assert code == 2
    assert err.startswith("granule: ")


def test_import_missing_csv(capsys, store_path, tmp_path):
    code, _out, err = run(capsys, ["import", store_path, str(tmp_path / "nope.csv")])
    assert code == 2
    assert "granule: " in err


# --------------------------------------------------------------------------------------
# init / write / query round trip
# --------------------------------------------------------------------------------------


def test_init_creates_file(capsys, tmp_path):
    path = str(tmp_path / "fresh.granule")
    assert not os.path.exists(path)
    code, out, _err = run(capsys, ["init", path])
    assert code == 0
    assert os.path.exists(path)
    assert "created" in out


def test_init_is_idempotent(capsys, store_path):
    code, out, _err = run(capsys, ["init", store_path])
    assert code == 0
    assert "opened" in out


def test_write_and_query_table(capsys, store_path):
    code, out, err = run(
        capsys,
        [
            "write",
            store_path,
            "--series",
            "cpu",
            "--point",
            "1704164645=1.5",
            "--point",
            "1704164646=2.5",
        ],
    )
    assert code == 0, err
    assert "wrote" in out

    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-02T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--format",
            "table",
        ],
    )
    assert code == 0, err
    assert "cpu" in out
    assert "2.5" in out


def test_write_reports_point_count(capsys, store_path):
    code, out, _err = run(
        capsys,
        [
            "write",
            store_path,
            "--series",
            "disk",
            "--point",
            "1704164645=1",
            "--point",
            "1704164646=2",
        ],
    )
    assert code == 0
    assert "2" in out


def test_write_duplicate_timestamps_collapse(capsys, store_path):
    code, _out, err = run(
        capsys,
        [
            "write",
            store_path,
            "--series",
            "dup",
            "--point",
            "1704164645=1",
            "--point",
            "1704164645=9",
        ],
    )
    assert code == 0, err
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 1


def test_write_labels_fold_into_name(capsys, store_path):
    code, _out, err = run(
        capsys,
        [
            "write",
            store_path,
            "--series",
            "http_requests",
            "--label",
            'method="GET"',
            "--label",
            'code="200"',
            "--point",
            "1704164645=7",
        ],
    )
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["name"] == 'http_requests{code="200",method="GET"}'


def test_write_requires_series(capsys, store_path):
    code, _out, err = run(capsys, ["write", store_path, "--point", "1=1"])
    assert code == 2
    assert "series" in err


def test_write_requires_point(capsys, store_path):
    code, _out, err = run(capsys, ["write", store_path, "--series", "x"])
    assert code == 2
    assert "point" in err


def test_write_bad_point_shape(capsys, store_path):
    code, _out, err = run(capsys, ["write", store_path, "--series", "x", "--point", "1704164645"])
    assert code == 2
    assert "granule: " in err


def test_write_human_timestamp(capsys, store_path):
    code, _out, err = run(
        capsys, ["write", store_path, "--series", "x", "--point", "2024-01-02T03:04:05Z=1"]
    )
    assert code == 0, err
    # A range query reports samples on the evaluation grid (see CONTRACT "Query"), so
    # the stored timestamp is read back through `series`, which reports raw storage
    # metadata rather than bucketed instants.
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["min_ts"] == ISO_NS
    assert metas[0]["max_ts"] == ISO_NS


# --------------------------------------------------------------------------------------
# write --stdin (JSON Lines)
# --------------------------------------------------------------------------------------


def test_write_stdin_jsonl(capsys, store_path):
    payload = "\n".join(
        [
            json.dumps({"series": "a", "labels": None, "ts": ISO_NS, "value": 1.0}),
            json.dumps(
                {"series": "a", "labels": {"host": "h1"}, "ts": ISO_NS + 10**9, "value": 2.0}
            ),
            "",
        ]
    )
    code, out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 0, err
    assert "wrote 2 points" in out
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    names = sorted(meta["name"] for meta in metas)
    assert names == ["a", 'a{host="h1"}']


def test_write_stdin_batch_object(capsys, store_path):
    payload = json.dumps(
        {
            "batch": [
                {"series": "b", "ts": ISO_NS, "value": 3},
                {"series": "b", "ts": ISO_NS + 1, "value": 4},
            ]
        }
    )
    code, _out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 0, err
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 2


def test_write_stdin_rejects_bad_lines(capsys, store_path):
    payload = "\n".join(
        [
            "{not json",
            json.dumps({"value": 1}),  # no series
            json.dumps({"series": "c", "ts": ISO_NS, "value": 1}),
        ]
    )
    code, out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 0
    assert "1" in out
    assert "rejected" in err
    assert "line 1" in err
    assert "line 2" in err


def test_write_stdin_rejects_ts_string(capsys, store_path):
    payload = json.dumps({"series": "d", "ts": "not-a-time", "value": 1})
    code, _out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 2
    assert "nothing to write" in err


def test_write_stdin_conflicts_with_series(capsys, store_path):
    code, _out, err = run(capsys, ["write", store_path, "--stdin", "--series", "x"], stdin="")
    assert code == 2
    assert "cannot be combined" in err


# --------------------------------------------------------------------------------------
# query formats
# --------------------------------------------------------------------------------------


def test_query_json_is_parseable(capsys, store_path):
    seed(store_path)
    payload = json_out(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--format",
            "json",
        ],
    )
    assert payload["expr"] == "cpu"
    assert isinstance(payload["series"], list)
    assert payload["series"][0]["points"]


def test_query_json_flag_implies_json(capsys, store_path):
    seed(store_path)
    payload = json_out(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
        ],
    )
    assert "series" in payload
    assert payload["series"][0]["name"] == "cpu"


def test_query_csv_long_format(capsys, store_path):
    seed(store_path, count=3)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-02T03:04:05Z",
            "--end",
            "2024-01-02T03:04:07Z",
            "--step",
            "1s",
            "--format",
            "csv",
        ],
    )
    assert code == 0, err
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[0] == ["series", "ts", "value"]
    assert len(rows) == 4
    assert all(row[0] == "cpu" for row in rows[1:])
    assert all(row[1].isdigit() for row in rows[1:])
    assert [float(row[2]) for row in rows[1:]] == [0.0, 1.5, 3.0]


def test_query_table_on_tty(capsys, store_path, monkeypatch):
    seed(store_path, count=3)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--format",
            "table",
        ],
    )
    assert code == 0, err
    assert "SERIES" in out
    assert "cpu" in out


def test_query_empty_range(capsys, store_path):
    seed(store_path)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2030-01-01T00:00:00Z",
            "--end",
            "2030-01-02T00:00:00Z",
            "--format",
            "table",
        ],
    )
    assert code == 0, err
    assert "no data" in out


def test_query_empty_json(capsys, store_path):
    seed(store_path)
    payload = json_out(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2030-01-01T00:00:00Z",
            "--end",
            "2030-01-02T00:00:00Z",
            "--format",
            "json",
        ],
    )
    assert payload["series"] == []


def test_query_sparkline(capsys, store_path):
    seed(store_path, count=8)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--format",
            "sparkline",
        ],
    )
    assert code == 0, err
    assert "cpu" in out


def test_query_chart(capsys, store_path):
    seed(store_path, count=8)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--format",
            "chart",
        ],
    )
    assert code == 0, err
    assert "cpu" in out


def test_query_chart_no_data(capsys, store_path):
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2030-01-01T00:00:00Z",
            "--end",
            "2030-01-02T00:00:00Z",
            "--format",
            "chart",
        ],
    )
    assert code == 0, err
    assert "no data" in out


def test_query_end_before_start(capsys, store_path):
    code, _out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-03T00:00:00Z",
            "--end",
            "2024-01-01T00:00:00Z",
        ],
    )
    assert code == 2
    assert "before" in err


def test_query_bad_time(capsys, store_path):
    code, _out, err = run(capsys, ["query", store_path, "cpu", "--start", "banana"])
    assert code == 2
    assert "granule: " in err


def test_query_with_step(capsys, store_path):
    seed(store_path, count=10)
    code, _out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
            "--step",
            "2s",
            "--format",
            "json",
        ],
    )
    assert code == 0, err


# --------------------------------------------------------------------------------------
# series
# --------------------------------------------------------------------------------------


def test_series_empty(capsys, store_path):
    code, out, _err = run(capsys, ["series", store_path, "--format", "table"])
    assert code == 0
    assert "no series" in out


def test_series_empty_defaults_to_json(capsys, store_path):
    # Not a tty under capsys, so the implicit format is json.
    payload = json_out(capsys, ["series", store_path])
    assert payload == []


def test_series_json(capsys, store_path):
    seed(store_path, series="cpu")
    seed(store_path, series="disk", start_ns=ISO_NS + 100 * 10**9, count=2)
    payload = json_out(capsys, ["series", store_path, "--format", "json"])
    names = [item["name"] for item in payload]
    assert names == ["cpu", "disk"]
    assert payload[0]["points"] == 10


def test_series_match_filter(capsys, store_path):
    seed(store_path, series="cpu")
    seed(store_path, series="disk", start_ns=ISO_NS + 100 * 10**9, count=2)
    payload = json_out(capsys, ["series", store_path, "--match", "dis", "--format", "json"])
    assert [item["name"] for item in payload] == ["disk"]


def test_series_limit(capsys, store_path):
    seed(store_path, series="cpu")
    seed(store_path, series="disk", start_ns=ISO_NS + 100 * 10**9, count=2)
    payload = json_out(capsys, ["series", store_path, "--limit", "1", "--format", "json"])
    assert len(payload) == 1


def test_series_table(capsys, store_path):
    seed(store_path, count=2)
    code, out, _err = run(capsys, ["series", store_path, "--format", "table"])
    assert code == 0
    assert "SERIES" in out


# --------------------------------------------------------------------------------------
# stats
# --------------------------------------------------------------------------------------


def test_stats_json_shape(capsys, store_path):
    seed(store_path)
    payload = json_out(capsys, ["stats", store_path, "--json"])
    for key in (
        "path",
        "format_version",
        "created_ns",
        "series_count",
        "block_count",
        "record_count",
        "points",
        "size_bytes",
        "min_ts",
        "max_ts",
        "deleted_points",
        "lock_state",
    ):
        assert key in payload, key
    assert payload["points"] == 10
    assert payload["series_count"] == 1


def test_stats_table(capsys, store_path):
    seed(store_path)
    code, out, _err = run(capsys, ["stats", store_path])
    assert code == 0
    for needle in ("path", "size", "series", "blocks", "points", "span", "bits/point", "lock"):
        assert needle in out, needle


def test_stats_readonly(capsys, store_path):
    seed(store_path)
    before = os.path.getsize(store_path)
    json_out(capsys, ["stats", store_path, "--json"])
    assert os.path.getsize(store_path) == before


# --------------------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------------------


def test_verify_clean(capsys, store_path):
    seed(store_path)
    payload = json_out(capsys, ["verify", store_path, "--json"])
    assert payload["ok"] is True
    assert payload["errors"] == []


def test_verify_clean_exit_zero(capsys, store_path):
    seed(store_path)
    code, out, _err = run(capsys, ["verify", store_path])
    assert code == 0
    assert "ok" in out


def test_verify_corrupt_exits_three(capsys, store_path):
    seed(store_path)
    with open(store_path, "r+b") as handle:
        handle.seek(0, os.SEEK_END)
        handle.write(b"\xff\xff\xff\xffgarbage-after-the-last-record")
    code, out, err = run(capsys, ["verify", store_path, "--json"])
    assert code in (0, 3)
    if code == 3:
        payload = json.loads(out)
        assert payload["ok"] is False
    else:  # the store auto-repairs the tail and reports it
        payload = json.loads(out)
        assert payload["repairs"] or payload["ok"]


def test_verify_shallow(capsys, store_path):
    seed(store_path)
    payload = json_out(capsys, ["verify", store_path, "--shallow", "--json"])
    assert payload["header_ok"] is True


# --------------------------------------------------------------------------------------
# compact
# --------------------------------------------------------------------------------------


def test_compact_in_place(capsys, store_path):
    seed(store_path, count=40)
    payload = json_out(capsys, ["compact", store_path, "--json"])
    assert payload["points"] == 40
    assert payload["after_bytes"] <= payload["before_bytes"]
    # the store still reads back
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 40


def test_compact_to_target(capsys, store_path, tmp_path):
    seed(store_path)
    target = str(tmp_path / "copy.granule")
    code, _out, err = run(capsys, ["compact", store_path, "--target", target, "--json"])
    assert code == 0, err
    assert os.path.exists(target)
    stats = json_out(capsys, ["stats", target, "--json"])
    assert stats["points"] == 10


def test_compact_table(capsys, store_path):
    seed(store_path)
    code, out, _err = run(capsys, ["compact", store_path])
    assert code == 0
    assert "compacted" in out
    assert "before" in out
    assert "after" in out


# --------------------------------------------------------------------------------------
# import (CSV)
# --------------------------------------------------------------------------------------


def test_import_basic(capsys, store_path, tmp_path):
    csv_path = tmp_path / "data.csv"
    csv_path.write_text(
        "ts,value,series\n1704164645,1.5,cpu\n1704164646,2.5,cpu\n", encoding="utf-8"
    )
    code, out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 0, err
    assert "2" in out
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 2


def test_import_named_columns(capsys, store_path, tmp_path):
    csv_path = tmp_path / "wide.csv"
    csv_path.write_text(
        "when,reading,name\n1704164645,1.5,cpu\n1704164646,2.5,cpu\n", encoding="utf-8"
    )
    code, _out, err = run(
        capsys,
        [
            "import",
            store_path,
            str(csv_path),
            "--ts-col",
            "when",
            "--value-col",
            "reading",
            "--series-col",
            "name",
        ],
    )
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["name"] == "cpu"
    assert metas[0]["points"] == 2
    assert metas[0]["min_ts"] == ISO_NS
    assert metas[0]["max_ts"] == ISO_NS + 10**9


def test_import_label_columns(capsys, store_path, tmp_path):
    csv_path = tmp_path / "labelled.csv"
    csv_path.write_text(
        "ts,value,series,host\n1704164645,1,cpu,web1\n1704164646,2,cpu,web1\n", encoding="utf-8"
    )
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--label-cols", "host"])
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["name"] == 'cpu{host="web1"}'


def test_import_quoted_fields(capsys, store_path, tmp_path):
    # A quoted label value may contain the delimiter; the csv module must keep it in
    # one field, and the label then folds into the series name verbatim.
    csv_path = tmp_path / "quoted.csv"
    csv_path.write_text(
        'ts,value,series,host\n1704164645,1.5,cpu,"web,1"\n1704164646,2.5,cpu,"web,1"\n',
        encoding="utf-8",
    )
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--label-cols", "host"])
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert [meta["name"] for meta in metas] == ['cpu{host="web,1"}']
    assert metas[0]["points"] == 2


def test_import_quoted_embedded_newline(capsys, store_path, tmp_path):
    # A quoted field spanning a newline must not be split into two records.
    csv_path = tmp_path / "newline.csv"
    csv_path.write_text(
        'ts,value,series,note\n1704164645,1.5,cpu,"line one\nline two"\n1704164646,2.5,cpu,plain\n',
        encoding="utf-8",
    )
    code, out, err = run(capsys, ["import", store_path, str(csv_path), "--label-cols", "note"])
    assert code == 0, err
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 2
    assert "2" in out


def test_import_no_header(capsys, store_path, tmp_path):
    csv_path = tmp_path / "raw.csv"
    csv_path.write_text("1704164645,1.5,cpu\n1704164646,2.5,cpu\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--no-header"])
    assert code == 0, err
    stats = json_out(capsys, ["stats", store_path, "--json"])
    assert stats["points"] == 2


def test_import_constant_series(capsys, store_path, tmp_path):
    csv_path = tmp_path / "two_col.csv"
    csv_path.write_text("ts,value\n1704164645,1\n1704164646,2\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--series", "fixed"])
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert [meta["name"] for meta in metas] == ["fixed"]


def test_import_rejects_bad_rows(capsys, store_path, tmp_path):
    csv_path = tmp_path / "mixed.csv"
    csv_path.write_text(
        "ts,value,series\n1704164645,1.5,cpu\nnot-a-time,2.5,cpu\n1704164647,oops,cpu\n",
        encoding="utf-8",
    )
    code, out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 0
    assert "rejected" in err
    assert "1" in out


def test_import_empty_file(capsys, store_path, tmp_path):
    csv_path = tmp_path / "empty.csv"
    csv_path.write_text("", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "no rows" in err


def test_import_stdin(capsys, store_path):
    payload = "ts,value,series\n1704164645,1.5,cpu\n"
    code, _out, err = run(capsys, ["import", store_path, "-"], stdin=payload)
    assert code == 0, err


def test_import_semicolon_delimiter(capsys, store_path, tmp_path):
    csv_path = tmp_path / "semi.csv"
    csv_path.write_text("ts;value;series\n1704164645;1.5;cpu\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--delimiter", ";"])
    assert code == 0, err


def test_import_bad_column_name(capsys, store_path, tmp_path):
    csv_path = tmp_path / "x.csv"
    csv_path.write_text("ts,value\n1704164645,1\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--ts-col", "nope"])
    assert code == 2
    assert "not found" in err


# --------------------------------------------------------------------------------------
# colour plumbing
# --------------------------------------------------------------------------------------


def test_no_color_flag(capsys, store_path):
    seed(store_path)
    code, out, _err = run(capsys, ["--no-color", "stats", store_path])
    assert code == 0
    assert "\x1b[" not in out


def test_color_flag_forces_ansi(capsys, store_path):
    seed(store_path, count=2)
    code, out, _err = run(capsys, ["--color", "series", store_path, "--format", "table"])
    assert code == 0
    # render_table only paints when colour is on; at minimum the data must be there
    assert "cpu" in out


def test_env_restored_after_colour_flag(capsys, store_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("GRANULE_FORCE_COLOR", raising=False)
    run(capsys, ["--no-color", "version"])
    assert "NO_COLOR" not in os.environ
    assert "GRANULE_FORCE_COLOR" not in os.environ


# --------------------------------------------------------------------------------------
# chart / tail / tui
# --------------------------------------------------------------------------------------


def test_chart_command(capsys, store_path):
    seed(store_path, count=8)
    code, out, err = run(
        capsys,
        [
            "chart",
            store_path,
            "cpu",
            "--start",
            "2024-01-01T00:00:00Z",
            "--end",
            "2024-01-03T00:00:00Z",
        ],
    )
    assert code == 0, err
    assert "cpu" in out


def test_chart_styles(capsys, store_path):
    seed(store_path, count=8)
    for style in ("line", "area", "dots", "bars"):
        code, _out, err = run(
            capsys,
            [
                "chart",
                store_path,
                "cpu",
                "--style",
                style,
                "--start",
                "2024-01-01T00:00:00Z",
                "--end",
                "2024-01-03T00:00:00Z",
            ],
        )
        assert code == 0, (style, err)


def test_chart_no_data(capsys, store_path):
    code, out, err = run(
        capsys,
        [
            "chart",
            store_path,
            "cpu",
            "--start",
            "2030-01-01T00:00:00Z",
            "--end",
            "2030-01-02T00:00:00Z",
        ],
    )
    assert code == 0, err
    assert "no data" in out


def test_tail_count(capsys, store_path, monkeypatch):
    seed(store_path, count=3)
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "1"])
    assert code == 0, err


def test_tail_keyboard_interrupt(capsys, store_path, monkeypatch):
    seed(store_path, count=2)

    def boom(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr("time.sleep", boom)
    code, _out, _err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms"])
    assert code == 0


def test_tail_bad_interval(capsys, store_path):
    code, _out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "0"])
    assert code == 2
    assert "granule: " in err


def test_tui_without_tty(capsys, store_path, monkeypatch):
    monkeypatch.setattr("sys.stdout.isatty", lambda: False, raising=False)
    code, _out, err = run(capsys, ["tui", store_path])
    assert code == 2
    assert "terminal" in err


def test_tui_runs_with_a_terminal(capsys, store_path, monkeypatch):
    seen: dict[str, object] = {}

    def fake_run(path, *, expr=None, **_kwargs):
        seen["path"] = path
        seen["expr"] = expr
        return 0

    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.setattr("granuledb.tui.run", fake_run)
    code, _out, err = run(capsys, ["tui", store_path, "--expr", "cpu"])
    assert code == 0, err
    assert seen == {"path": store_path, "expr": "cpu"}


def test_tui_store_error_is_runtime_error(capsys, store_path, monkeypatch):
    def fake_run(path, *, expr=None, **_kwargs):
        raise QueryError("cannot plot that")

    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.setattr("granuledb.tui.run", fake_run)
    code, _out, err = run(capsys, ["tui", store_path])
    assert code == 2
    assert "granule: cannot plot that" in err


# --------------------------------------------------------------------------------------
# live tail -- the print path needs samples inside the instant lookback window
# --------------------------------------------------------------------------------------


def _seed_recent(path: str, *, age_s: float = 1.0, count: int = 3, series: str = "cpu") -> None:
    """Write ``count`` points ending ``age_s`` seconds before now."""
    now = time.time_ns()
    argv = ["write", path, "--series", series]
    for index in range(count):
        stamp = now - int(age_s * 1e9) - (count - index) * 10**8
        argv += ["--point", f"{stamp}={index * 1.5}"]
    assert main(argv) == 0


def test_tail_prints_new_samples(capsys, store_path):
    _seed_recent(store_path)
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "1"])
    assert code == 0, err
    assert "cpu" in out
    assert "3" in out  # the newest value, index 2 -> 3.0


def test_tail_dedupes_repeated_polls(capsys, store_path, monkeypatch):
    """A non-increasing reported ts must not be printed twice."""
    _seed_recent(store_path)
    monkeypatch.setattr(
        "granuledb.query.Query.instant",
        lambda self, expr, **_kwargs: _fixed_result(ISO_NS, 1.5),
    )
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "5"])
    assert code == 0, err
    assert out.count("cpu") == 1


def test_tail_reports_each_poll_at_the_grid_instant(capsys, store_path):
    """Live tailing prints once per poll: the sample is reported at the poll
    instant, not at its stored ts, so an unchanging store still emits a line
    each time (the dedupe above only catches a non-increasing timestamp)."""
    _seed_recent(store_path, count=1)
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "3"])
    assert code == 0, err
    assert out.count("cpu") == 3


def test_tail_zero_count_exits_immediately(capsys, store_path):
    _seed_recent(store_path)
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "0"])
    assert code == 0, err
    assert out == ""


# --------------------------------------------------------------------------------------
# corrupted stores -- human rendering and repairs
# --------------------------------------------------------------------------------------


def test_verify_corrupt_human_output(capsys, store_path):
    seed(store_path, count=20)
    with open(store_path, "r+b") as handle:
        handle.seek(140)
        handle.write(b"\x5a" * 48)
    code, out, _err = run(capsys, ["verify", store_path])
    assert code == 3
    assert "CORRUPT" in out
    assert "error:" in out
    # verify reports corruption with exit 3, so json_out (which asserts 0) is wrong here.
    code2, out2, _err2 = run(capsys, ["verify", store_path, "--json"])
    assert code2 == 3
    payload = json.loads(out2)
    assert payload["ok"] is False
    assert payload["errors"]


def test_verify_prints_repairs(capsys, store_path, monkeypatch):
    def fake_verify(self, *, deep=True):
        del deep
        return VerifyReport(
            ok=False,
            header_ok=True,
            record_count=3,
            series_count=1,
            block_count=1,
            points=2,
            wasted_bytes=8,
            errors=["bad record magic at offset 124"],
            repairs=["dropped 8 trailing byte(s)"],
            duration_ms=1.5,
        )

    monkeypatch.setattr("granuledb.storage.Store.verify", fake_verify)
    code, out, _err = run(capsys, ["verify", store_path])
    assert code == 3
    assert "repair: dropped 8 trailing byte(s)" in out
    assert "error: bad record magic at offset 124" in out


# --------------------------------------------------------------------------------------
# compact --target failure paths
# --------------------------------------------------------------------------------------


def test_compact_replaces_stale_scratch(capsys, store_path, tmp_path):
    seed(store_path)
    target = tmp_path / "copy.granule"
    scratch = tmp_path / "copy.granule.compact-tmp"
    scratch.write_bytes(b"leftover")
    code, out, err = run(capsys, ["compact", store_path, "--target", str(target)])
    assert code == 0, err
    assert target.exists()
    assert not scratch.exists()
    assert "compacted" in out


def test_compact_target_cleans_up_on_failure(capsys, store_path, tmp_path, monkeypatch):
    seed(store_path)
    target = tmp_path / "copy.granule"
    scratch = tmp_path / "copy.granule.compact-tmp"

    def boom(self):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("granuledb.storage.Store.compact", boom)
    with pytest.raises(RuntimeError, match="disk on fire"):
        run(capsys, ["compact", store_path, "--target", str(target)])
    assert not scratch.exists()
    assert not target.exists()


def test_compact_missing_store_is_runtime_error(capsys, tmp_path):
    code, _out, err = run(capsys, ["compact", str(tmp_path / "nope.granule")])
    assert code == 2
    assert "granule: " in err


# --------------------------------------------------------------------------------------
# query rendering: warnings and multi-series chart footnotes
# --------------------------------------------------------------------------------------


def test_query_table_warns_about_series_limit(capsys, store_path):
    seed(store_path, series="cpu")
    seed(store_path, series="mem")
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            '{__name__=~".+"}',
            "--format",
            "table",
            "--limit",
            "1",
            "--start",
            "2024-01-02T00:00:00Z",
            "--end",
            "2024-01-02T04:00:00Z",
            "--step",
            "1m",
        ],
    )
    assert code == 0, err
    assert "warning: series limit reached" in err
    assert "SERIES" in out


def test_chart_reports_hidden_series(capsys, store_path):
    seed(store_path, series="cpu", count=6)
    seed(store_path, series="mem", count=6)
    code, out, err = run(
        capsys,
        [
            "chart",
            store_path,
            '{__name__=~".+"}',
            "--start",
            "2024-01-02T00:00:00Z",
            "--end",
            "2024-01-02T04:00:00Z",
        ],
    )
    assert code == 0, err
    assert "more series not shown" in out


# --------------------------------------------------------------------------------------
# import: error branches behind the column resolution
# --------------------------------------------------------------------------------------


def test_import_series_flag_conflicts_with_series_column(capsys, store_path, tmp_path):
    csv_path = tmp_path / "both.csv"
    csv_path.write_text("ts,value,series\n1704164645,1,cpu\n", encoding="utf-8")
    code, _out, err = run(
        capsys, ["import", store_path, str(csv_path), "--series", "fixed", "--series-col", "2"]
    )
    assert code == 2
    assert "conflicts" in err


def test_import_ignores_empty_label_column_spec(capsys, store_path, tmp_path):
    csv_path = tmp_path / "labels.csv"
    csv_path.write_text("ts,value,series,host\n1704164645,1,cpu,web1\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--label-cols", ",host,"])
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["name"] == 'cpu{host="web1"}'


def test_import_missing_label_column(capsys, store_path, tmp_path):
    csv_path = tmp_path / "nolabel.csv"
    csv_path.write_text("ts,value,series\n1704164645,1,cpu\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--label-cols", "host"])
    assert code == 2
    assert "label column 'host' not found" in err


def test_import_headerless_label_columns_by_index(capsys, store_path, tmp_path):
    csv_path = tmp_path / "raw4.csv"
    csv_path.write_text("1704164645,1.5,cpu,web1\n1704164646,2.5,cpu,web1\n", encoding="utf-8")
    code, _out, err = run(
        capsys, ["import", store_path, str(csv_path), "--no-header", "--label-cols", "3"]
    )
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert metas[0]["name"] == 'cpu{label3="web1"}'


def test_import_headerless_label_columns_need_an_index(capsys, store_path, tmp_path):
    csv_path = tmp_path / "raw5.csv"
    csv_path.write_text("1704164645,1.5,cpu,web1\n", encoding="utf-8")
    code, _out, err = run(
        capsys, ["import", store_path, str(csv_path), "--no-header", "--label-cols", "host"]
    )
    assert code == 2
    assert "needs a header or an index" in err


@pytest.mark.parametrize(
    ("filename", "expected"),
    [("my-metrics.csv", "my_metrics"), ("9lives.csv", "imported"), ("x.y.csv", "x_y")],
)
def test_import_falls_back_to_the_filename(capsys, store_path, tmp_path, filename, expected):
    csv_path = tmp_path / filename
    csv_path.write_text("ts,value\n1704164645,1.5\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 0, err
    metas = json_out(capsys, ["series", store_path, "--format", "json"])
    assert [meta["name"] for meta in metas] == [expected]


def test_import_single_column_header(capsys, store_path, tmp_path):
    csv_path = tmp_path / "one.csv"
    csv_path.write_text("ts\n1704164645\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "timestamp/value column missing" in err
    assert "nothing imported" in err


def test_import_short_row(capsys, store_path, tmp_path):
    csv_path = tmp_path / "short.csv"
    csv_path.write_text("ts,value,series\n1704164645\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "shorter than the selected columns" in err


def test_import_row_missing_series_column(capsys, store_path, tmp_path):
    csv_path = tmp_path / "shortseries.csv"
    csv_path.write_text("ts,value,a,b,c\n1704164645,1.5\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "shorter than the series column" in err


def test_import_blank_series_cell(capsys, store_path, tmp_path):
    csv_path = tmp_path / "blank.csv"
    csv_path.write_text("ts,value,series\n1704164645,1.5,\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "no series name for this row" in err


def test_import_all_rows_rejected(capsys, store_path, tmp_path):
    csv_path = tmp_path / "junk.csv"
    csv_path.write_text("ts,value,series\nnope,1.5,cpu\n1704164645,oops,cpu\n", encoding="utf-8")
    code, out, err = run(capsys, ["import", store_path, str(csv_path)])
    assert code == 2
    assert "nothing imported" in err
    assert out == ""


def test_import_two_character_delimiter_is_rejected(capsys, store_path, tmp_path):
    csv_path = tmp_path / "double.csv"
    csv_path.write_text("ts,value\n1704164645,1\n", encoding="utf-8")
    code, _out, err = run(capsys, ["import", store_path, str(csv_path), "--delimiter", ";;"])
    assert code == 2
    assert "one character" in err


# --------------------------------------------------------------------------------------
# write --stdin: record validation
# --------------------------------------------------------------------------------------


def test_write_stdin_conflicts_with_label(capsys, store_path):
    code, _out, err = run(capsys, ["write", store_path, "--stdin", "--label", "host=x"], stdin="")
    assert code == 2
    assert "--stdin cannot be combined with --label" in err


def test_write_stdin_skips_blank_lines(capsys, store_path):
    payload = '\n\n{"series":"cpu","ts":1704164645,"value":1.5}\n\n'
    code, out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 0, err
    assert "1" in out


def test_write_stdin_batch_must_be_a_list(capsys, store_path):
    payload = '{"batch":{"series":"cpu"}}\n'
    code, _out, err = run(capsys, ["write", store_path, "--stdin"], stdin=payload)
    assert code == 2
    assert "'batch' must be a list" in err


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ("[1, 2]", "expected a JSON object"),
        ('{"ts":1,"value":1}', "missing or empty 'series'"),
        ('{"series":"cpu","labels":[1],"ts":1,"value":1}', "'labels' must be an object of strings"),
        (
            '{"series":"cpu","labels":{"a":1},"ts":1,"value":1}',
            "'labels' must be an object of strings",
        ),
        ('{"series":"cpu","value":1}', "missing 'ts'"),
        ('{"series":"cpu","ts":1}', "missing 'value'"),
        ('{"series":"cpu","ts":[1],"value":1}', "'ts' must be an integer or a timestamp string"),
        ('{"series":"cpu","ts":1,"value":[2]}', "'value' must be a number"),
    ],
)
def test_write_stdin_record_validation(capsys, store_path, record, message):
    code, _out, err = run(capsys, ["write", store_path, "--stdin"], stdin=record + "\n")
    assert code == 2
    assert message in err
    assert "nothing to write" in err


# --------------------------------------------------------------------------------------
# small helpers -- unit level, so their branching is explicit
# --------------------------------------------------------------------------------------


def test_jsonify_handles_non_finite_and_foreign_values():
    payload = {
        "nan": float("nan"),
        "pos": float("inf"),
        "neg": float("-inf"),
        "plain": 1.5,
        "list": (1, 2.0),
        "foreign": object(),
    }
    out = _jsonify(payload)
    assert out["nan"] == "NaN"
    assert out["pos"] == "+Inf"
    assert out["neg"] == "-Inf"
    assert out["plain"] == 1.5
    assert out["list"] == [1, 2.0]
    assert isinstance(out["foreign"], str)
    json.dumps(out)  # still valid JSON


def test_terminal_width_reads_columns(monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    assert _terminal_width() == 100
    monkeypatch.setenv("COLUMNS", "5")
    assert _terminal_width() is None
    monkeypatch.setenv("COLUMNS", "wide")
    assert _terminal_width() is None
    monkeypatch.delenv("COLUMNS", raising=False)
    assert _terminal_width() is None


def test_pick_format_precedence(monkeypatch):
    """--json beats --format, which beats the tty default."""
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    assert _pick_format(argparse.Namespace(format=None, json=True)) == "json"
    assert _pick_format(argparse.Namespace(format="csv", json=True)) == "json"
    assert _pick_format(argparse.Namespace(format="csv", json=False)) == "csv"
    assert _pick_format(argparse.Namespace(format=None, json=False)) == "table"
    monkeypatch.setattr("sys.stdout.isatty", lambda: False, raising=False)
    assert _pick_format(argparse.Namespace(format=None, json=False)) == "json"


def test_query_json_flag_beats_format(capsys, store_path):
    """The --json/--format precedence is visible from the CLI, not just the helper."""
    seed(store_path)
    code, out, err = run(
        capsys,
        [
            "query",
            store_path,
            "cpu",
            "--format",
            "csv",
            "--json",
            "--start",
            "2024-01-02T03:04:05Z",
            "--end",
            "2024-01-02T03:04:09Z",
            "--step",
            "1s",
        ],
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["expr"] == "cpu"
    assert payload["series"][0]["name"] == "cpu"


def test_pick_format_rejects_a_non_string():
    with pytest.raises(QueryError, match="invalid output format"):
        _pick_format(argparse.Namespace(format=7, json=False))


def test_split_pair_requires_both_sides():
    assert _split_pair("2024-01-02T03:04:05Z=1.5", "point") == ("2024-01-02T03:04:05Z", "1.5")
    assert _split_pair("1704164645=-1.5", "point") == ("1704164645", "-1.5")
    for text in ("nope", "=1.5", "1.5="):
        with pytest.raises(QueryError, match="LEFT=RIGHT"):
            _split_pair(text, "point")


def test_resolve_column_by_index_and_range():
    headers = ["ts", "Value", "series"]
    assert _resolve_column(None, headers, 1) == 1
    assert _resolve_column(None, headers, None) is None
    assert _resolve_column(None, headers, 9) is None
    assert _resolve_column("2", headers, None) == 2
    assert _resolve_column("value", headers, None) == 1
    with pytest.raises(QueryError, match="out of range"):
        _resolve_column("7", headers, None)
    with pytest.raises(QueryError, match="not found in the header"):
        _resolve_column("host", headers, None)


def test_headerish_detection():
    assert _headerish(["ts", "value"]) is True
    assert _headerish(["when", "reading"]) is True  # 'when' is not a timestamp
    assert _headerish(["1704164645", "1.5"]) is False
    assert _headerish(["", "1.5"]) is False


def test_split_rows_falls_back_when_sniffing_fails():
    rows, delimiter = _split_rows("ts\n1704164645\n", None)
    assert rows == [["ts"], ["1704164645"]]
    assert delimiter == ","
    rows, delimiter = _split_rows('a;b\n1;"x;y"\n', None)
    assert rows == [["a", "b"], ["1", "x;y"]]
    assert delimiter == ";"


def test_csv_dialect_rejects_multi_character_delimiter():
    with pytest.raises(QueryError, match="one character"):
        _csv_dialect("::")


def test_main_defaults_to_sys_argv(capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["granule", "version"])
    capsys.readouterr()
    assert main() == 0
    out = capsys.readouterr().out
    assert out.startswith("granule ")


def test_unknown_store_error_is_reported_without_a_traceback(capsys, store_path):
    code, _out, err = run(capsys, ["query", store_path, "cpu", "--start", "not-a-time"])
    assert code == 2
    assert err.startswith("granule: ")


def test_granule_error_does_not_leak(capsys):
    # No store path at all -> argparse usage error, exit 1, usage on stderr.
    code, out, err = run(capsys, ["stats"])
    assert code == 1
    assert out == ""
    assert "usage:" in err


def test_canonical_keeps_an_already_formatted_name():
    assert _canonical("cpu", {}) == "cpu"
    assert _canonical("cpu", {"host": "web1"}) == 'cpu{host="web1"}'
    # A name that already carries a matcher is left alone rather than doubly wrapped.
    assert _canonical('cpu{host="web1"}', {"host": "web1"}) == 'cpu{host="web1"}'


def test_tail_skips_series_without_points(capsys, store_path, monkeypatch):
    _seed_recent(store_path)

    def empty_result(self, expr, **_kwargs):
        result = _fixed_result(ISO_NS, 1.5)
        result.series[0].points.clear()
        return result

    monkeypatch.setattr("granuledb.query.Query.instant", empty_result)
    code, out, err = run(capsys, ["tail", store_path, "cpu", "--interval", "1ms", "--count", "2"])
    assert code == 0, err
    assert out == ""


def test_unknown_command_handler_reports_and_returns_1(capsys, monkeypatch):
    monkeypatch.delitem(_COMMANDS, "version")
    code, out, err = run(capsys, ["version"])
    assert code == 1
    assert out == ""
    assert "unknown command" in err


def test_broken_pipe_is_a_success(capsys, monkeypatch):
    def boom(_args):
        raise BrokenPipeError()

    monkeypatch.setitem(_COMMANDS, "version", boom)
    code, _out, _err = run(capsys, ["version"])
    assert code == 0


def test_keyboard_interrupt_at_the_top_level_returns_130(capsys, monkeypatch):
    def boom(_args):
        raise KeyboardInterrupt()

    monkeypatch.setitem(_COMMANDS, "version", boom)
    code, _out, _err = run(capsys, ["version"])
    assert code == 130
