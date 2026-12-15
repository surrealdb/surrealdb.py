import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, ClassVar

import pytest

from surrealdb.connections.async_ws import AsyncWsSurrealConnection
from surrealdb.connections.blocking_http import BlockingHttpSurrealConnection
from surrealdb.connections.blocking_ws import BlockingWsSurrealConnection
from surrealdb.connections.health import health_url
from surrealdb.connections.import_export import endpoint_url
from surrealdb.connections.url import Url
from surrealdb.errors import SurrealError

JOIN_CASES = [
    ("http://h:8000", "/rpc", "http://h:8000/rpc"),
    ("http://h:8000/", "/rpc", "http://h:8000/rpc"),
    ("http://h:8000/rpc", "/rpc", "http://h:8000/rpc"),
    ("http://h:8000?tenant=a", "/rpc", "http://h:8000/rpc?tenant=a"),
    ("http://h:8000/?tenant=a", "/rpc", "http://h:8000/rpc?tenant=a"),
    ("https://h/db/rpc?tenant=a", "/rpc", "https://h/db/rpc?tenant=a"),
    ("https://h/db/?tenant=a#top", "/health", "https://h/db/health?tenant=a#top"),
    ("ws://h:8000#frag", "/rpc", "ws://h:8000/rpc#frag"),
    (
        "wss://proxy.example.com/db?token=x",
        "/rpc",
        "wss://proxy.example.com/db/rpc?token=x",
    ),
    (
        "wss://proxy.example.com/db/?token=x",
        "/import",
        "wss://proxy.example.com/db/import?token=x",
    ),
    ("ws://h:8000?a=1&b=2", "export", "ws://h:8000/export?a=1&b=2"),
]


@pytest.mark.parametrize(("url", "endpoint", "expected"), JOIN_CASES)
def test_join_keeps_query_and_fragment_after_the_path(
    url: str, endpoint: str, expected: str
) -> None:
    assert Url(url).join(endpoint) == expected


def test_join_on_an_embedded_url_appends_to_the_raw_url() -> None:
    assert Url("mem://").join("/rpc") == "mem:///rpc"
    assert Url("memory").join("/rpc") == "memory/rpc"


def test_raw_url_still_carries_the_query() -> None:
    assert Url("http://h:8000/rpc?tenant=a").raw_url == "http://h:8000?tenant=a"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://h?t=a", "http://h/health?t=a"),
        ("https://h/db?t=a#f", "https://h/db/health?t=a#f"),
        ("ws://h:8000/rpc?t=a", "http://h:8000/health?t=a"),
        ("wss://h/db/?t=a", "https://h/db/health?t=a"),
    ],
)
def test_health_url_keeps_the_query(url: str, expected: str) -> None:
    assert health_url(Url(url)) == expected


@pytest.mark.parametrize(
    ("url", "path", "expected"),
    [
        ("http://h?t=a", "/import", "http://h/import?t=a"),
        ("https://h/db?t=a#f", "/export", "https://h/db/export?t=a#f"),
        ("ws://h:8000/rpc?t=a", "/export", "http://h:8000/export?t=a"),
        ("wss://h/db/?t=a", "/import", "https://h/db/import?t=a"),
    ],
)
def test_import_export_endpoint_keeps_the_query(
    url: str, path: str, expected: str
) -> None:
    assert endpoint_url(Url(url), path) == expected


@pytest.mark.usefixtures("no_version_handshake")
def test_blocking_ws_targets_the_rpc_path_before_the_query() -> None:
    connection = BlockingWsSurrealConnection("wss://h/db?token=x")
    assert connection.raw_url == "wss://h/db/rpc?token=x"


def test_async_ws_targets_the_rpc_path_before_the_query() -> None:
    connection = AsyncWsSurrealConnection("ws://h:8000?tenant=a")
    assert connection.raw_url == "ws://h:8000/rpc?tenant=a"


class _Recorder(BaseHTTPRequestHandler):
    paths: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).paths.append(self.path)
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return None


def test_http_request_sends_the_query_after_the_rpc_path() -> None:
    _Recorder.paths = []
    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = BlockingHttpSurrealConnection(
            f"http://127.0.0.1:{server.server_port}?tenant=a"
        )
        with pytest.raises(SurrealError):
            connection.version()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert _Recorder.paths
    assert set(_Recorder.paths) == {"/rpc?tenant=a"}
