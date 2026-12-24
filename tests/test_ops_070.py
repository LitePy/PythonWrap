"""0.7.0 ops: distributed force_open/force_close, Redis/SQL policy watches, probe kinds."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from python_wrap import CircuitBreaker, RedisBreakerState
from python_wrap.circuit import CircuitState
from python_wrap.health import HealthRegistry
from python_wrap.local_state import SQLiteBreakerState
from python_wrap.policies import PolicyRegistry
from python_wrap.shared import AsyncRedisBreakerState


def test_force_close_local() -> None:
    breaker = CircuitBreaker(name="loc", failure_threshold=1)
    breaker.force_open()
    assert breaker.state is CircuitState.OPEN
    breaker.force_close()
    assert breaker.state is CircuitState.CLOSED
    assert breaker(lambda: 1)() == 1


def test_force_open_close_propagate_through_sqlite(tmp_path: Path) -> None:
    state = SQLiteBreakerState(tmp_path / "b.db")
    a = CircuitBreaker(name="v", backend=state, failure_threshold=1)
    b = CircuitBreaker(name="v", backend=state, failure_threshold=1)
    a.force_open()
    assert b.state is CircuitState.OPEN
    b.force_close()
    assert a.state is CircuitState.CLOSED
    state.close()


class ScriptedRedis:
    """Records script arguments and answers with a fixed breaker row."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.ops: list[Any] = []

    def _row(self) -> list[Any]:
        return [1, self.state, 1, 0, 2000, 0, 0, 0, 0, 0, self.state]

    def eval(self, *args: Any) -> Any:
        self.ops.append(args)
        return self._row()

    evalsha = eval


class AsyncScriptedRedis(ScriptedRedis):
    async def eval(self, *args: Any) -> Any:  # type: ignore[override]
        await asyncio.sleep(0)
        self.ops.append(args)
        return self._row()

    evalsha = eval


def _saw(client: ScriptedRedis, op: str) -> bool:
    return any(op in map(str, call) for call in client.ops)


def test_redis_backend_receives_force_ops() -> None:
    client = ScriptedRedis("open")
    breaker = CircuitBreaker(name="r", backend=RedisBreakerState(client))
    breaker.force_open()
    assert _saw(client, "force_open")
    client.state = "closed"
    breaker.force_close()
    assert _saw(client, "force_close")


def test_async_redis_backend_receives_force_ops() -> None:
    client = AsyncScriptedRedis("open")
    breaker = CircuitBreaker(name="ar", backend=AsyncRedisBreakerState(client))
    asyncio.run(breaker.aforce_open())
    assert _saw(client, "force_open")
    client.state = "closed"
    asyncio.run(breaker.aforce_close())
    assert _saw(client, "force_close")


def _wait(cond: Callable[[], bool], timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class FakeRedis:
    def __init__(self, value: Any = None) -> None:
        self.value = value

    def get(self, key: str) -> Any:
        return self.value


def test_watch_redis_reloads_and_stops() -> None:
    registry = PolicyRegistry()
    client = FakeRedis(json.dumps({"api": {"retry": {"max_attempts": 2}}}).encode())
    watch = registry.watch_redis(client, "k", interval=0.02)
    assert registry._settings["api"]["retry"]["max_attempts"] == 2
    client.value = '{"api": {"retry": {"max_attempts": 3}}}'
    assert _wait(lambda: registry._settings["api"]["retry"]["max_attempts"] == 3)
    watch.stop()
    assert not watch.alive


def test_watch_redis_toml_and_on_error() -> None:
    registry = PolicyRegistry()
    errors: list[Exception] = []
    client = FakeRedis("[api.retry]\nmax_attempts = 1\n")
    watch = registry.watch_redis(client, "k", interval=0.02, on_error=errors.append)
    assert registry._settings["api"]["retry"]["max_attempts"] == 1
    client.value = "{not valid"
    assert _wait(lambda: bool(errors))
    assert registry._settings["api"]["retry"]["max_attempts"] == 1  # bad document keeps current
    watch.stop()


def test_watch_sql_dbapi_reloads_and_stops() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        conn.execute("CREATE TABLE p (doc TEXT)")
        conn.execute("INSERT INTO p VALUES (?)", ('{"db": {"retry": {"max_attempts": 1}}}',))
        registry = PolicyRegistry()
        watch = registry.watch_sql(conn, "SELECT doc FROM p", interval=0.02)
        assert registry._settings["db"]["retry"]["max_attempts"] == 1
        conn.execute("UPDATE p SET doc=?", ('{"db": {"retry": {"max_attempts": 4}}}',))
        assert _wait(lambda: registry._settings["db"]["retry"]["max_attempts"] == 4)
        watch.stop()
        assert not watch.alive
    finally:
        conn.close()


def test_liveness_vs_readiness_with_tripped_breaker() -> None:
    reg = HealthRegistry()
    breaker = CircuitBreaker(name="vendor", failure_threshold=1)
    reg.register("vendor", breaker)  # default kind: readiness
    reg.register_check("process", lambda: True, kind="liveness")
    breaker.force_open()
    assert not reg.is_ready()
    assert reg.is_live()
    assert reg.readiness()["components"].keys() == {"vendor"}
    assert reg.liveness()["components"].keys() == {"process"}
    reg.register_check("both", lambda: False, kind="both")
    assert not reg.is_live()
    assert "both" in reg.readiness()["components"]
    assert {"both", "vendor", "process"} <= reg.report().keys()
    with pytest.raises(ValueError):
        reg.register_check("x", lambda: True, kind="nope")
