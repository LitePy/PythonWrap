"""Shared fixtures.

``fake_clock`` replaces every time source in ``python_wrap._core`` (via the public
``python_wrap.testing`` helpers) so time-based decorators can be tested instantly:
``sleep``/``async_sleep`` advance the clock instead of waiting.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from python_wrap.testing import FakeClock as FakeClock
from python_wrap.testing import fake_clock as _fake_clock


@pytest.fixture
def fake_clock() -> Iterator[FakeClock]:
    with _fake_clock() as clock:
        yield clock


class _RespClient:
    """Minimal RESP client over a Unix socket; enough for the scripts' ``eval``/``get``."""

    def __init__(self, path: str) -> None:
        self.path = path

    def execute(self, *args: object) -> object:
        import socket

        values = [v if isinstance(v, bytes) else str(v).encode() for v in args]
        payload = b"*" + str(len(values)).encode() + b"\r\n"
        for value in values:
            payload += b"$" + str(len(value)).encode() + b"\r\n" + value + b"\r\n"
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3)
            conn.connect(self.path)
            conn.sendall(payload)
            stream = conn.makefile("rb")

            def read() -> object:
                line = stream.readline()
                if not line:
                    raise RuntimeError("Redis disconnected")
                kind, body = line[:1], line[1:-2]
                if kind == b"-":
                    raise RuntimeError(body.decode())
                if kind == b":":
                    return int(body)
                if kind == b"+":
                    return body
                size = int(body)
                if size < 0:
                    return None
                if kind == b"*":
                    return [read() for _ in range(size)]
                value = stream.read(size)
                stream.read(2)
                return value

            return read()

    def get(self, key: str) -> object:
        return self.execute("GET", key)

    def set(self, key: str, value: bytes, *, px: int) -> object:
        return self.execute("SET", key, value, "PX", px)

    def delete(self, *keys: str) -> object:
        return self.execute("DEL", *keys)

    def eval(self, script: str, count: int, *args: object) -> object:
        return self.execute("EVAL", script, count, *args)


@pytest.fixture(scope="session")
def redis_server_client() -> Iterator[_RespClient]:
    """A real redis-server on a Unix socket; fails (not skips) when PW_REQUIRE_REDIS=1."""
    import os
    import shutil
    import socket
    import subprocess
    import tempfile
    import time
    from pathlib import Path

    executable = shutil.which("redis-server")
    if executable is None or not hasattr(socket, "AF_UNIX"):
        if os.environ.get("PW_REQUIRE_REDIS") == "1":
            pytest.fail("redis-server and Unix sockets required")
        pytest.skip("redis-server and Unix sockets required")
    with tempfile.TemporaryDirectory(prefix="pw-redis-", dir="/tmp") as root:
        path = str(Path(root) / "r.sock")
        proc = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", path, "--save", "", "--appendonly", "no"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            client = _RespClient(path)
            for _ in range(100):
                if Path(path).exists():
                    break
                if proc.poll() is not None:
                    log = proc.stdout.read().decode()
                    sandboxed = "Operation not permitted" in log
                    if sandboxed and os.environ.get("PW_REQUIRE_REDIS") != "1":
                        pytest.skip("sandbox prohibits Redis socket binding")
                    pytest.fail(log)
                time.sleep(0.01)
            assert client.execute("PING") == b"PONG"
            yield client
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class FailingThenRecoveringClient:
    """Proxy over a real client. While ``down`` is true every command raises ConnectionError."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.down = False

    def __getattr__(self, name: str) -> object:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def command(*args: object, **kwargs: object) -> object:
            if self.down:
                raise ConnectionError("store down")
            return target(*args, **kwargs)

        return command


@pytest.fixture
def failing_then_recovering_client(
    redis_server_client: _RespClient,
) -> Iterator[FailingThenRecoveringClient]:
    proxy = FailingThenRecoveringClient(redis_server_client)
    yield proxy
    proxy.down = False


@pytest.fixture(autouse=True)
def _no_hint_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exact hinted waits are asserted here; hint jitter has its own tests."""
    import importlib

    monkeypatch.setattr(importlib.import_module("python_wrap.retry"), "HINT_JITTER", 0.0)
