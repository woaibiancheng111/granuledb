"""Read-only HTTP API for a GranuleDB store.

Two surfaces share one server: a small JSON API under ``/api/v1`` and a Prometheus text
exposition endpoint at ``/metrics``. Standard library only (``http.server``), read-only by
default, single-threaded with a 16-connection backlog — this is a sidecar for a local
store, not a production web service.

Routes
------
``GET /``                       landing page with the query form
``GET /healthz``                ``{"status": "ok", ...}``
``GET /api/v1/series``          every series (``match[]`` selectors supported)
``GET /api/v1/query``           instant query (``query``, ``time``)
``GET /api/v1/query_range``     range query (``query``, ``start``, ``end``, ``step``)
``GET /api/v1/stats``           store statistics
``GET /metrics``                Prometheus text exposition format
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .errors import GranuleError
from .query import Query
from .storage import Store

if TYPE_CHECKING:  # pragma: no cover
    from socketserver import BaseServer  # noqa: F401

__all__ = ["GranuleHTTPHandler", "build_server", "serve"]

_JSON = "application/json; charset=utf-8"
_TEXT = "text/plain; charset=utf-8"
_HTML = "text/html; charset=utf-8"

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GranuleDB</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; background: #0b0f14; color: #d7e2ea;
         font: 15px/1.6 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  main { max-width: 52rem; margin: 0 auto; padding: 3rem 1.25rem 6rem; }
  h1 { font-size: 1.6rem; letter-spacing: .02em; margin: 0 0 .25rem; }
  h1 span { color: #6ee7a8; }
  p.lede { color: #7f97a8; margin: 0 0 2rem; }
  form { display: flex; gap: .5rem; flex-wrap: wrap; margin-bottom: 1.5rem; }
  input { flex: 1 1 22rem; min-width: 12rem; padding: .6rem .75rem; border-radius: .4rem;
          border: 1px solid #223040; background: #111823; color: inherit; font: inherit; }
  button { padding: .6rem 1.1rem; border-radius: .4rem; border: 0; background: #6ee7a8;
           color: #06210f; font: inherit; font-weight: 600; cursor: pointer; }
  pre { background: #111823; border: 1px solid #1d2a38; border-radius: .6rem;
        padding: 1rem; overflow: auto; min-height: 8rem; }
  a { color: #6ee7a8; }
  code { color: #9fd6ff; }
  ul { padding-left: 1.1rem; }
</style>
</head>
<body><main>
  <h1>Granule<span>DB</span></h1>
  <p class="lede">single file &middot; zero dependencies &middot; Gorilla compression</p>
  <form onsubmit="event.preventDefault(); go();">
    <input id="q" value="sum by (job) (rate(http_requests_total[5m]))"
           placeholder="PromQL-flavoured expression" autocomplete="off" autofocus>
    <button>Run</button>
  </form>
  <pre id="out">Press Run to query {{series}} series &middot; {{points}} points</pre>
  <p>Endpoints:
    <a href="/api/v1/series">/api/v1/series</a> &middot;
    <a href="/api/v1/stats">/api/v1/stats</a> &middot;
    <a href="/metrics">/metrics</a> &middot;
    <a href="/healthz">/healthz</a>
  </p>
<script>
async function go() {
  const out = document.getElementById('out');
  const expr = document.getElementById('q').value;
  out.textContent = 'querying…';
  try {
    const r = await fetch('/api/v1/query?query=' + encodeURIComponent(expr));
    const data = await r.json();
    if (data.status === 'error') { out.textContent = 'error: ' + data.error; return; }
    const lines = [];
    for (const s of data.data.result) {
      lines.push(s.metric.__name__ + (s.value ? ' = ' + s.value[1] : ''));
    }
    out.textContent = lines.length ? lines.join('\\n') : 'no data';
  } catch (e) { out.textContent = 'error: ' + e; }
}
</script>
</main></body></html>
"""


def _encode_prometheus_label_value(value: str) -> str:
    """Escape a label value for the Prometheus text exposition format."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_prometheus_value(value: float) -> str:
    """Render a float the way Prometheus clients expect it."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


class GranuleHTTPHandler(BaseHTTPRequestHandler):
    """Request handler bound to a :class:`Store` through the server instance."""

    server_version = "GranuleDB/0.1"
    protocol_version = "HTTP/1.1"

    # --- plumbing -------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:
        """Route access logs to stderr, prefixed, and keep them compact."""
        sys.stderr.write("[granule] %s - %s\n" % (self.address_string(), format % args))

    @property
    def _store(self) -> Store:
        store: Store = self.server.store  # type: ignore[attr-defined]
        return store

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, allow_nan=True, default=str).encode("utf-8")
        self._send(status, body, _JSON)

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"status": "error", "error": message})

    # --- routing --------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            self._route()
        except GranuleError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except BrokenPipeError:  # pragma: no cover - client hung up
            pass
        except Exception as exc:  # pragma: no cover - defensive
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "%s: %s" % (type(exc).__name__, exc))

    def _route(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query, keep_blank_values=True)

        if path == "/":
            stats = self._store.stats()
            page = INDEX_HTML.replace("{series}", str(stats.series_count)).replace(
                "{points}", str(stats.points)
            )
            self._send(HTTPStatus.OK, page.encode("utf-8"), _HTML)
            return
        if path == "/healthz":
            stats = self._store.stats()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "series": stats.series_count,
                    "points": stats.points,
                    "size_bytes": stats.size_bytes,
                },
            )
            return
        if path == "/metrics":
            self._send(HTTPStatus.OK, self._prometheus().encode("utf-8"), _TEXT)
            return
        if path == "/api/v1/series":
            self._api_series(params)
            return
        if path == "/api/v1/stats":
            self._send_json(
                HTTPStatus.OK, {"status": "success", "data": self._store.stats().to_dict()}
            )
            return
        if path == "/api/v1/query":
            self._api_query(params)
            return
        if path == "/api/v1/query_range":
            self._api_query_range(params)
            return
        self._error(HTTPStatus.NOT_FOUND, "unknown path: %s" % unquote(parsed.path))

    # --- helpers ---------------------------------------------------------
    @staticmethod
    def _one(params: Dict[str, List[str]], key: str) -> Optional[str]:
        values = params.get(key)
        if not values:
            return None
        return values[0]

    def _parse_time(self, text: Optional[str]) -> Optional[int]:
        if text is None or text == "":
            return None
        from .parse import parse_time

        return parse_time(text)

    def _parse_step(self, text: Optional[str]) -> Optional[int]:
        if text is None or text == "":
            return None
        from .parse import parse_duration

        return parse_duration(text)

    def _series_list(self) -> List[str]:
        return [meta.name for meta in self._store.series()]

    # --- API -------------------------------------------------------------
    def _api_series(self, params: Dict[str, List[str]]) -> None:
        from .query import Query

        query = Query(self._store)
        matches = params.get("match[]") or params.get("match") or []
        names: List[str] = []
        if matches:
            for selector in matches:
                names.extend(s.name for s in query.select(selector))
        else:
            names = self._series_list()
        seen = set()
        ordered: List[str] = []
        for name in names:
            if name not in seen:
                seen.add(name)
                ordered.append(name)
        self._send_json(HTTPStatus.OK, {"status": "success", "data": ordered})

    def _instant_result(self, query: Query, expr: str, at: Optional[int]) -> List[Dict[str, Any]]:
        """Render an instant query as Prometheus's ``vector`` result type.

        Walks the typed :class:`QueryResult` rather than its ``to_dict()`` view: the
        dict is for the wire, and re-reading it here would mean un-packing ``object``
        values that were already ``int`` and ``float`` on the dataclass.
        """
        result = query.instant(expr, at=at)
        rendered: List[Dict[str, Any]] = []
        for series in result.series:
            last = series.points[-1] if series.points else None
            rendered.append(
                {
                    "metric": dict(series.labels, **{"__name__": series.metric}),
                    "value": [last.ts / 1e9, _format_prometheus_value(last.value)]
                    if last is not None
                    else [0, "NaN"],
                }
            )
        return rendered

    def _api_query(self, params: Dict[str, List[str]]) -> None:
        expr = self._one(params, "query")
        if not expr:
            self._error(HTTPStatus.BAD_REQUEST, "missing required parameter 'query'")
            return
        at = self._parse_time(self._one(params, "time"))
        query = Query(self._store)
        rendered = self._instant_result(query, expr, at)
        self._send_json(
            HTTPStatus.OK,
            {
                "status": "success",
                "data": {"resultType": "vector", "result": rendered},
            },
        )

    def _api_query_range(self, params: Dict[str, List[str]]) -> None:
        expr = self._one(params, "query")
        if not expr:
            self._error(HTTPStatus.BAD_REQUEST, "missing required parameter 'query'")
            return
        end = self._parse_time(self._one(params, "end"))
        if end is None:
            end = time.time_ns()
        start = self._parse_time(self._one(params, "start"))
        if start is None:
            start = end - 3600 * 1_000_000_000
        if start >= end:
            raise GranuleError("'start' must be before 'end'")
        step = self._parse_step(self._one(params, "step"))
        query = Query(self._store)
        result = query.query(expr, start=start, end=end, step=step)
        rendered: List[Dict[str, Any]] = []
        for series in result.series:
            values = [
                [point.ts / 1e9, _format_prometheus_value(point.value)] for point in series.points
            ]
            rendered.append(
                {
                    "metric": dict(series.labels, **{"__name__": series.metric}),
                    "values": values,
                }
            )
        self._send_json(
            HTTPStatus.OK,
            {
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": rendered,
                    "step": (result.step or 0) / 1e9,
                },
            },
        )

    # --- Prometheus exposition ------------------------------------------
    def _prometheus(self) -> str:
        store = self._store
        lines: List[str] = []
        stats = store.stats()
        lines.append("# HELP granuledb_store_series Number of series in the store.")
        lines.append("# TYPE granuledb_store_series gauge")
        lines.append("granuledb_store_series %d" % stats.series_count)
        lines.append("# HELP granuledb_store_points Live points in the store.")
        lines.append("# TYPE granuledb_store_points gauge")
        lines.append("granuledb_store_points %d" % stats.points)
        lines.append("# HELP granuledb_store_size_bytes Size of the store file on disk.")
        lines.append("# TYPE granuledb_store_size_bytes gauge")
        lines.append("granuledb_store_size_bytes %d" % stats.size_bytes)
        for meta in store.series():
            if not meta.points:
                continue
            latest_ts = meta.max_ts
            if latest_ts is None:
                continue
            try:
                samples = list(store.read(meta.name, start=latest_ts, end=latest_ts + 1))
            except GranuleError:  # pragma: no cover - defensive
                continue
            if not samples:
                continue
            last_value = samples[-1][1]
            if not math.isfinite(last_value):
                continue
            if meta.labels:
                label_text = ",".join(
                    '%s="%s"' % (key, _encode_prometheus_label_value(meta.labels[key]))
                    for key in sorted(meta.labels)
                )
                name = "%s{%s}" % (meta.metric, label_text)
            else:
                name = meta.metric
            lines.append("# TYPE %s gauge" % meta.metric)
            lines.append("%s %s" % (name, _format_prometheus_value(last_value)))
        lines.append("")
        return "\n".join(lines)


def build_server(
    store_path: str | "os.PathLike[str]",
    *,
    host: str = "127.0.0.1",
    port: int = 8428,
    readonly: bool = True,
) -> Tuple[ThreadingHTTPServer, Store]:
    """Open the store and bind an HTTP server for it (does not start serving)."""
    store = Store.open(store_path, create=not readonly, readonly=readonly)
    server = ThreadingHTTPServer((host, port), GranuleHTTPHandler)
    server.daemon_threads = True
    server.store = store  # type: ignore[attr-defined]
    return server, store


def serve(
    store_path: str | "os.PathLike[str]",
    *,
    host: str = "127.0.0.1",
    port: int = 8428,
    readonly: bool = True,
) -> None:
    """Serve a store over HTTP until interrupted. Blocks the calling thread."""
    server, store = build_server(store_path, host=host, port=port, readonly=readonly)
    bound_host, bound_port = server.server_address[:2]
    # ``server_address`` is typed as ``str | bytes | bytearray`` even though every
    # inet socket returns ``str``; normalise it so the log line cannot print a
    # ``b'0.0.0.0'`` literal on a host that hands back bytes.
    display_host = (
        bound_host.decode("ascii", "replace")
        if isinstance(bound_host, (bytes, bytearray))
        else bound_host
    )
    if display_host in ("0.0.0.0", "::"):
        display_host = "127.0.0.1"
    # ``os.fspath`` may hand back bytes for a ``PathLike[bytes]``; ``fsdecode`` is the
    # one that always gives a printable ``str``, which is what a log line wants.
    display_path: str = os.fsdecode(store_path)
    print(f"granule: serving {display_path} on http://{display_host}:{bound_port}")
    print("granule: press Ctrl-C to stop")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print()
    finally:
        server.shutdown()
        server.server_close()
        store.close()


if __name__ == "__main__":  # pragma: no cover
    if len(sys.argv) < 2:
        print("usage: python -m granuledb.serve STORE [HOST] [PORT]")
        raise SystemExit(2)
    serve(
        sys.argv[1],
        host=sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1",
        port=int(sys.argv[3]) if len(sys.argv) > 3 else 8428,
    )
