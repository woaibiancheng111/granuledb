"""End-to-end tests for the read-only HTTP surface.

The server is bound to port 0 so the suite never collides with a running process, and each
test drives real HTTP requests through ``http.client`` — no mocking of the socket layer.
"""

from __future__ import annotations

import http.client
import json
import threading
from typing import Iterator, Tuple
from urllib.parse import quote

import pytest

from granuledb import Query, Store
from granuledb.errors import GranuleError
from granuledb.serve import build_server

SECOND = 1_000_000_000
T0 = 1_700_000_000 * SECOND


@pytest.fixture()
def store_path(tmp_path):
    path = tmp_path / "serve.granule"
    with Store.open(str(path)) as store:
        ts = [T0 + i * 15 * SECOND for i in range(60)]
        values = [float(i * 3) for i in range(60)]
        store.append('http_requests_total{job="api",env="prod"}', ts, values)
        store.append('http_requests_total{job="web",env="prod"}', ts, [float(i) for i in range(60)])
        store.append('queue_depth{queue="ingest"}', ts, [10.0 + (i % 7) for i in range(60)])
    return path


@pytest.fixture()
def server(store_path) -> Iterator[Tuple[http.client.HTTPConnection, int]]:
    httpd, store = build_server(str(store_path), host="127.0.0.1", port=0, readonly=True)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
    thread.daemon = True
    thread.start()
    port = httpd.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        yield conn, port
    finally:
        conn.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        store.close()


def get(conn: http.client.HTTPConnection, path: str) -> Tuple[int, str, bytes]:
    conn.request("GET", quote(path, safe="/?=&%[]{}:,"))
    response = conn.getresponse()
    body = response.read()
    return response.status, response.getheader("Content-Type") or "", body


#: Instant queries need an explicit ``time``: the samples live in 2023, and the server
#: would otherwise evaluate "now" with a five-minute lookback and correctly find nothing.
LAST_NS = T0 + 59 * 15 * SECOND


def test_index_page(server):
    conn, _ = server
    status, ctype, body = get(conn, "/")
    assert status == 200
    assert "text/html" in ctype
    text = body.decode("utf-8")
    assert "Granule" in text
    assert "3" in text  # series count injected


def test_healthz(server):
    conn, _ = server
    status, ctype, body = get(conn, "/healthz")
    assert status == 200
    assert "application/json" in ctype
    payload = json.loads(body)
    assert payload["status"] == "ok"
    assert payload["series"] == 3
    assert payload["points"] == 180


def test_series_endpoint(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/series")
    assert status == 200
    payload = json.loads(body)
    assert payload["status"] == "success"
    names = payload["data"]
    assert len(names) == 3
    assert all(name.startswith(("http_requests_total", "queue_depth")) for name in names)


def test_series_endpoint_with_match(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/series?match%5B%5D=" + 'http_requests_total{job="api"}')
    assert status == 200
    payload = json.loads(body)
    assert payload["data"] == ['http_requests_total{env="prod",job="api"}']


def test_stats_endpoint(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/stats")
    assert status == 200
    payload = json.loads(body)
    data = payload["data"]
    assert data["series_count"] == 3
    assert data["points"] == 180
    assert data["size_bytes"] > 64


def test_instant_query(server):
    conn, _ = server
    query = 'http_requests_total{job="api"}'
    status, _, body = get(conn, "/api/v1/query?query=" + query + "&time=1700000885")
    assert status == 200, body
    payload = json.loads(body)
    assert payload["status"] == "success"
    result = payload["data"]["result"]
    assert len(result) == 1
    metric = result[0]["metric"]
    assert metric["__name__"] == "http_requests_total"
    assert metric["job"] == "api"
    ts, value = result[0]["value"]
    assert float(value) == pytest.approx(177.0)
    assert float(ts) == pytest.approx(LAST_NS / 1e9)


def test_instant_query_requires_expression(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/query")
    assert status == 400
    payload = json.loads(body)
    assert payload["status"] == "error"
    assert "query" in payload["error"]


def test_instant_query_rejects_bad_syntax(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/query?query=" + "sum by (" + "&time=1700000885")
    assert status == 400
    assert "error" in json.loads(body)


def test_instant_query_with_no_data_in_lookback_is_empty(server):
    """The historical samples fall outside a five-minute lookback from now."""
    conn, _ = server
    status, _, body = get(conn, "/api/v1/query?query=" + 'http_requests_total{job="api"}')
    assert status == 200, body
    assert json.loads(body)["data"]["result"] == []


def test_range_query(server):
    (
        conn,
        _,
    ) = server
    path = (
        "/api/v1/query_range?query="
        + 'queue_depth{queue="ingest"}'
        + "&start=%d&end=%d&step=60s" % (T0, T0 + 60 * 15 * SECOND)
    )
    status, _, body = get(conn, path)
    assert status == 200, body
    payload = json.loads(body)
    assert payload["status"] == "success"
    assert payload["data"]["resultType"] == "matrix"
    series = payload["data"]["result"]
    assert len(series) == 1
    values = series[0]["values"]
    assert len(values) >= 10
    assert all(len(item) == 2 for item in values)
    step_seconds = payload["data"]["step"]
    assert step_seconds == pytest.approx(60.0, rel=1e-6)


def test_range_query_defaults(server):
    conn, _ = server
    status, _, body = get(conn, "/api/v1/query_range?query=queue_depth")
    assert status == 200, body
    assert json.loads(body)["data"]["resultType"] == "matrix"


def test_range_query_start_after_end(server):
    conn, _ = server
    status, _, body = get(
        conn,
        "/api/v1/query_range?query=queue_depth&start=%d&end=%d" % (T0 + SECOND, T0),
    )
    assert status == 400
    assert "before" in json.loads(body)["error"]


def test_prometheus_exposition(server):
    conn, _ = server
    status, ctype, body = get(conn, "/metrics")
    assert status == 200
    assert "text/plain" in ctype
    text = body.decode("utf-8")
    assert "# TYPE granuledb_store_series gauge" in text
    assert "granuledb_store_series 3" in text
    assert "granuledb_store_points 180" in text
    assert 'http_requests_total{env="prod",job="api"} 177' in text
    assert text.endswith("\n")


def test_unknown_path(server):
    conn, _ = server
    status, _, body = get(conn, "/nope")
    assert status == 404
    payload = json.loads(body)
    assert payload["status"] == "error"
    assert "unknown path" in payload["error"]


def test_head_request(server):
    conn, _ = server
    conn.request("HEAD", "/healthz")
    response = conn.getresponse()
    assert response.status == 200
    assert int(response.getheader("Content-Length")) > 0
    assert response.read() == b""


def test_cors_header(server):
    conn, _ = server
    conn.request("GET", "/healthz")
    response = conn.getresponse()
    response.read()
    assert response.getheader("Access-Control-Allow-Origin") == "*"


def test_query_engine_agrees_with_api(store_path):
    """The HTTP layer and the library must produce the same numbers."""
    with Store.open(str(store_path), readonly=True) as store:
        expected = Query(store).instant('http_requests_total{job="web"}', at=LAST_NS)
        expected_value = expected.series[0].points[-1].value

    httpd, opened = build_server(str(store_path), host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
    thread.daemon = True
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        path = (
            "/api/v1/query?query="
            + 'http_requests_total{job="web"}'
            + "&time=%d" % (LAST_NS // 1_000_000_000)
        )
        status, _, body = get(conn, path)
        conn.close()
        assert status == 200
        value = float(json.loads(body)["data"]["result"][0]["value"][1])
        assert value == pytest.approx(expected_value)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        opened.close()


def test_serve_refuses_missing_store(tmp_path):
    missing = tmp_path / "nope.granule"
    with pytest.raises(GranuleError):
        build_server(str(missing), readonly=True)
