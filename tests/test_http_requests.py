"""``mount_policy`` on a real ``requests.Session`` against a local ``http.server``.

The server binds to port 0 and the test reads the port back, so nothing leaves the
machine and nothing collides with other processes.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

requests = pytest.importorskip("requests", reason="the requests package is not installed")

from python_wrap.circuit import CircuitBreaker  # noqa: E402
from python_wrap.deadline import deadline  # noqa: E402
from python_wrap.errors import CircuitOpenError  # noqa: E402
from python_wrap.http import HttpPolicy, HttpRetryPolicy, mount_policy  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        server = self.server
        with server.lock:  # type: ignore[attr-defined]
            server.hits.append((self.command, self.path))  # type: ignore[attr-defined]
            status = server.statuses.get(self.path, 200)  # type: ignore[attr-defined]
            delay = server.delay  # type: ignore[attr-defined]
        if delay:
            time.sleep(delay)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.hits: list[tuple[str, str]] = []
        self.statuses: dict[str, int] = {}
        self.delay = 0.0
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def count(self, method: str, path: str) -> int:
        with self.lock:
            return self.hits.count((method, path))


@pytest.fixture
def local_server():
    server = _Server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # ignore proxy variables: the server is local
    return session


def test_mount_policy_5xx_counts_and_4xx_does_not(local_server):
    server = local_server
    server.statuses.update({"/boom": 500, "/missing": 404})
    breaker = CircuitBreaker(name="http-requests-5xx", failure_threshold=2, recovery_timeout=60)
    session = _session()
    mount_policy(session, HttpPolicy(breaker=breaker, retry=HttpRetryPolicy(max_attempts=1)))

    for _ in range(5):
        assert session.get(server.url + "/missing").status_code == 404
    assert breaker.state == "closed"  # client errors are not dependency failures

    assert session.get(server.url + "/boom").status_code == 500
    assert breaker.state == "closed"
    assert session.get(server.url + "/boom").status_code == 500  # second 5xx opens it
    assert breaker.state == "open"

    before = server.count("GET", "/boom") + server.count("GET", "/missing")
    with pytest.raises(CircuitOpenError):
        session.get(server.url + "/boom")
    after = server.count("GET", "/boom") + server.count("GET", "/missing")
    assert after == before  # an open breaker sends nothing to the server


def test_mount_policy_timeout_shortened_to_deadline(local_server):
    server = local_server
    server.delay = 3.0  # the server answers only after the deadline has passed
    session = _session()
    mount_policy(session, HttpPolicy(read_timeout=10, retry=HttpRetryPolicy(max_attempts=1)))

    started = time.monotonic()
    with deadline(0.5), pytest.raises(requests.exceptions.Timeout):
        session.get(server.url + "/slow")
    elapsed = time.monotonic() - started
    # The configured read timeout is 10 s; without the shortening this call would have
    # waited for the 3 s answer and returned 200.
    assert elapsed < 2.5


def test_post_is_not_retried_without_idempotency_key(local_server):
    server = local_server
    server.statuses.update({"/orders": 503})
    session = _session()
    mount_policy(session, HttpPolicy(retry=HttpRetryPolicy(max_attempts=3, delay=0)))

    assert session.post(server.url + "/orders", data=b"x").status_code == 503
    assert server.count("POST", "/orders") == 1  # not repeated: POST is not idempotent

    keyed = {"Idempotency-Key": "order-1"}
    assert session.post(server.url + "/orders", data=b"x", headers=keyed).status_code == 503
    assert server.count("POST", "/orders") == 1 + 3  # with the key, all three attempts ran

    assert session.get(server.url + "/orders").status_code == 503
    assert server.count("GET", "/orders") == 3  # GET is retried by default
