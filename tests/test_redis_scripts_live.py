"""Each Lua script runs on a real redis-server and returns the answers its callers rely on.

The tests here drive the scripts through the public classes and record which script
text reached ``EVAL``, so a script that the server rejects, or that no test reaches,
fails loudly. ``tests/test_stability.py`` checks that every module-level script has a
test in this file or in ``tests/test_redis_backends.py``.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from python_wrap.agents import _REDIS_CLAIM, _REDIS_SETTLE, EffectRecord, RedisEffectStore
from python_wrap.circuit import CircuitBreaker
from python_wrap.coordination import _LEASE, RedisLock
from python_wrap.errors import CircuitOpenError
from python_wrap.llm import _REDIS_ADD, RedisBudgetBackend
from python_wrap.llm_shared import _LUA_STEP, RedisTokenWindow
from python_wrap.quotas import _QUOTA, _WINDOW, Quota, QuotaExhausted, RedisWindow
from python_wrap.retry import RetryBudget
from python_wrap.shared import _BREAKER, _BUDGET, RedisBreakerState, RedisRetryBudget


class Recording:
    """Forwards to a real client and remembers every script sent with ``eval``."""

    def __init__(self, inner):
        self.inner = inner
        self.scripts: list[str] = []

    def eval(self, script, count, *args):
        self.scripts.append(script)
        return self.inner.eval(script, count, *args)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Client:
    def __init__(self, path):
        self.path = path

    def execute(self, *args):
        values = [value if isinstance(value, bytes) else str(value).encode() for value in args]
        payload = (
            b"*"
            + str(len(values)).encode()
            + b"\r\n"
            + b"".join(
                b"$" + str(len(value)).encode() + b"\r\n" + value + b"\r\n" for value in values
            )
        )
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3)
            conn.connect(self.path)
            conn.sendall(payload)
            stream = conn.makefile("rb")

            def read():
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
                assert stream.read(2) == b"\r\n"
                return value

            return read()

    def get(self, key):
        return self.execute("GET", key)

    def set(self, key, value, **kw):
        args = ["SET", key, value]
        for k, v in kw.items():
            args.extend([k.upper(), v])
        return self.execute(*args)

    def delete(self, *keys):
        return self.execute("DEL", *keys)

    def unlink(self, *keys):
        return self.execute("UNLINK", *keys)

    def eval(self, script, count, *args):
        return self.execute("EVAL", script, count, *args)

    def hmget(self, key, *fields):
        return self.execute("HMGET", key, *fields)

    def hget(self, key, field):
        return self.execute("HGET", key, field)

    def pttl(self, key):
        return self.execute("PTTL", key)

    def scan_iter(self, **kw):
        cursor = 0
        while True:
            cursor, keys = self.execute(
                "SCAN", cursor, "MATCH", kw["match"], "COUNT", kw.get("count", 200)
            )
            yield from keys
            if int(cursor) == 0:
                break


@pytest.fixture(scope="module")
def redis_client():
    executable = shutil.which("redis-server")
    if executable is None or not hasattr(socket, "AF_UNIX"):
        if os.environ.get("PW_REQUIRE_REDIS") == "1":
            pytest.fail("redis-server and Unix sockets required")
        pytest.skip("redis-server and Unix sockets required")
    # Short path for macOS's AF_UNIX length limit.
    with tempfile.TemporaryDirectory(prefix="pw-redis-", dir="/tmp") as root:
        path = str(Path(root) / "r.sock")
        proc = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", path, "--save", "", "--appendonly", "no"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            client = Client(path)
            for _ in range(100):
                if Path(path).exists():
                    break
                if proc.poll() is not None:
                    log = proc.stdout.read().decode()
                    if (
                        "Operation not permitted" in log
                        and os.environ.get("PW_REQUIRE_REDIS") != "1"
                    ):
                        pytest.skip("sandbox prohibits Redis socket binding")
                    pytest.fail(log)
                time.sleep(0.01)
            assert client.execute("PING") == b"PONG"
            yield client
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_quota_script_runs_live(redis_client):
    rec = Recording(redis_client)
    key = _name("live-quota")
    quota = Quota(3, client=rec, key=key, ttl=60)
    assert [quota.take(), quota.take()] == [2, 1]
    assert quota.remaining == 1
    assert 0 < int(redis_client.pttl(key)) <= 60_000  # the TTL was applied on first use
    assert quota.take() == 0
    with pytest.raises(QuotaExhausted):
        quota.take()
    assert redis_client.get(key) == b"3"  # the refused take did not increment
    assert quota.remaining == 0
    quota.reset()
    assert quota.remaining == 3
    assert len(rec.scripts) >= 4
    assert _QUOTA in rec.scripts  # the module constant is the script Quota.take sends


def test_window_script_runs_live(redis_client):
    rec = Recording(redis_client)
    window = RedisWindow(rec, _name("live-window"), calls=2, period=0.3)
    assert window.acquire() == 0 and window.acquire() == 0
    wait = window.acquire()
    assert 0 < wait <= 0.3  # third call refused: seconds until the oldest slot expires
    time.sleep(wait + 0.05)
    assert window.acquire() == 0  # the expired slot is freed on the server clock
    assert _WINDOW in rec.scripts
    window.clear()
    assert window.acquire() == 0


def test_token_window_script_runs_live(redis_client):
    rec = Recording(redis_client)
    window = RedisTokenWindow(rec, _name("live-tokens"), on_backend_error="raise")
    assert window.reserve(4, capacity=10, rate=1.0) == 0.0
    level = window.level(10, 1.0)
    assert 5.0 < level < 6.5  # 10 - 4, plus the refill since the reserve
    wait = window.reserve(10, capacity=10, rate=1.0)
    assert 3.0 < wait <= 4.0  # about 4 tokens short at one token per second
    window.force(8, capacity=10, rate=1.0)  # about 6 available: the forced take is 2 in debt
    assert -2.1 < window.level(10, 1.0) < 0
    assert _LUA_STEP in rec.scripts


def test_lease_script_runs_live(redis_client):
    rec = Recording(redis_client)
    lock = RedisLock(rec, _name("live-lease") + ":")
    assert lock.acquire("job", "t1", ttl=30) is True
    assert lock.acquire("job", "t2", ttl=30) is False  # capacity one
    assert lock.renew("job", "t1", ttl=30) is True
    assert lock.renew("job", "t2", ttl=30) is False
    assert lock.release("job", "t2") is False  # a non-owner cannot release
    assert lock.release("job", "t1") is True
    assert lock.acquire("job", "t2", ttl=30) is True
    assert lock.acquire("pool", "a", ttl=30, limit=2) is True
    assert lock.acquire("pool", "b", ttl=30, limit=2) is True
    assert lock.acquire("pool", "c", ttl=30, limit=2) is False
    assert lock.acquire("short", "s", ttl=0.2) is True
    time.sleep(0.35)
    assert lock.acquire("short", "n", ttl=30) is True  # the expired lease was dropped
    assert _LEASE in rec.scripts


def test_breaker_script_runs_live(redis_client):
    rec = Recording(redis_client)
    state = RedisBreakerState(rec, _name("live-breaker") + ":", state_ttl=0)
    breaker = CircuitBreaker(name=_name("live-breaker-name"), failure_threshold=2, backend=state)

    def boom():
        raise RuntimeError("down")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            breaker.call(boom)
    assert breaker.state.value == "open"
    with pytest.raises(CircuitOpenError):
        breaker.call(lambda: "never")
    assert _BREAKER in rec.scripts


def test_retry_budget_script_runs_live(redis_client):
    rec = Recording(redis_client)
    budget = RetryBudget(
        ratio=0.5, min_per_second=0, window=10, backend=RedisRetryBudget(rec, _name("live-budget"))
    )
    for _ in range(4):
        budget.deposit()
    # Allowance is 0.5 * 4 requests = 2 retries, so the third withdrawal is refused.
    assert [budget.try_withdraw(), budget.try_withdraw(), budget.try_withdraw()] == [
        True,
        True,
        False,
    ]
    assert _BUDGET in rec.scripts


def test_spend_counter_script_runs_live(redis_client):
    rec = Recording(redis_client)
    backend = RedisBudgetBackend(rec, _name("live-spend"))
    assert backend.add("team", 5, 0.25, ttl=60) == (5, 0.25)
    assert backend.add("team", 7, 0.5, ttl=60) == (12, 0.75)
    assert backend.get("team") == (12, 0.75)
    assert 0 < int(redis_client.pttl(backend._key("team"))) <= 60_000
    backend.delete("team")
    assert backend.get("team") == (0, 0.0)
    assert _REDIS_ADD in rec.scripts


def test_effect_ledger_scripts_run_live(redis_client):
    rec = Recording(redis_client)
    store = RedisEffectStore(rec, _name("live-effects") + ":")
    first = EffectRecord(key="call-1", tool="pay", state="started", owner="own-1")
    assert store.claim(first, 60, None) is None  # the first claim wins
    rival = EffectRecord(key="call-1", tool="pay", state="started", owner="own-2")
    seen = store.claim(rival, 60, "")
    assert seen is not None and seen.owner == "own-1"  # a second claim sees the holder
    done = EffectRecord(
        key="call-1", tool="pay", state="succeeded", owner="own-1", has_result=True, result=42
    )
    assert store.settle(done, 60) is True
    stale = EffectRecord(key="call-1", tool="pay", state="failed", owner="own-2")
    assert store.settle(stale, 60) is False  # a stale owner cannot overwrite the outcome
    got = store.get("call-1")
    assert got is not None and got.state == "succeeded" and got.result == 42
    assert _REDIS_CLAIM in rec.scripts and _REDIS_SETTLE in rec.scripts
