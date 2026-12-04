"""Store-down rules for caches, token windows, leases, bulkheads and quotas (0.4.1 step).

Defaults are unchanged in 0.4.x: caches allow, token windows fall back to a local bucket,
breakers, windows, quotas, bulkheads and budgets raise. ``configure(backend_errors=)``
overrides the default of every backend that is built without an explicit mode.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from python_wrap.async_cache import AsyncRedisStore, amemoize
from python_wrap.bulkhead import Bulkhead
from python_wrap.caching import memoize
from python_wrap.circuit import CircuitBreaker
from python_wrap.config import configured
from python_wrap.coordination import AsyncRedisLock, Lease, RedisLock
from python_wrap.events import listening
from python_wrap.llm_shared import RedisTokenWindow
from python_wrap.quotas import Quota
from python_wrap.shared import RedisBreakerState, SharedBulkhead
from python_wrap.stores import RedisStore, json_codec


class Dead:
    """A synchronous client whose every command fails."""

    def _down(self, *args: object, **kwargs: object) -> object:
        raise ConnectionError("store down")

    eval = evalsha = get = set = delete = acquire = release = renew = _down


class AsyncDead:
    """An asynchronous client whose every command fails."""

    async def _down(self, *args: object, **kwargs: object) -> object:
        raise ConnectionError("store down")

    eval = evalsha = get = set = delete = acquire = release = renew = _down


def _names(events: list[Any]) -> list[str]:
    return [e.name for e in events]


def _store(prefix: str, **kwargs: Any) -> RedisStore:
    dumps, loads = json_codec()
    return RedisStore(Dead(), prefix, dumps=dumps, loads=loads, **kwargs)


def test_cache_store_reads_project_default() -> None:
    with configured(backend_errors="raise"), pytest.raises(ConnectionError):
        _store("cfg-raise:").get("k")
    with configured(backend_errors="local"):  # a cache treats local as allow
        assert _store("cfg-local:").get("k") is None
    assert _store("cfg-none:").get("k") is None  # built-in default: allow
    with configured(backend_errors="raise"):
        explicit = _store("cfg-explicit:", on_backend_error="allow")
        assert explicit.get("k") is None  # the argument wins over the project default


def test_fail_open_alias_warns_and_maps() -> None:
    with pytest.warns(DeprecationWarning, match="0.6.0"):
        strict = _store("alias-strict:", fail_open=False)
    assert strict.fail_open is False
    with pytest.raises(ConnectionError):
        strict.get("k")
    with pytest.warns(DeprecationWarning, match="0.6.0"):
        lenient = _store("alias-lenient:", fail_open=True)
    assert lenient.fail_open is True and lenient.get("k") is None
    with pytest.warns(DeprecationWarning, match="0.6.0"):
        ignored = _store("alias-ignored:", on_backend_error="raise", fail_open=True)
    assert ignored.on_backend_error == "raise"
    with pytest.raises(ValueError):
        _store("alias-bad:", on_backend_error="nope")


def test_token_window_emits_backend_error_and_falls_back_local() -> None:
    window = RedisTokenWindow(Dead(), f"tok-{uuid.uuid4().hex[:6]}")
    assert window.on_backend_error == "local"
    events: list[Any] = []
    with listening(events.append):
        assert window.reserve(100, 100, 1.0) == 0.0  # admitted from the local bucket
        assert window.reserve(100, 100, 1.0) > 0.0  # the local bucket is now full
        window.force(10, 100, 1.0)
    names = _names(events)
    assert names.count("backend.error") == 1  # later calls skip the dead store
    assert "rate_limit.store_error" in names


def test_token_window_allow_admits() -> None:
    window = RedisTokenWindow(Dead(), f"tok-{uuid.uuid4().hex[:6]}", on_backend_error="allow")
    assert [window.reserve(1000, 100, 1.0) for _ in range(3)] == [0.0, 0.0, 0.0]
    assert window.level(100, 1.0) == 100.0


def test_memoize_lock_computes_when_lease_store_is_down() -> None:
    calls: list[int] = []

    @memoize(store=RedisStore(Dead(), "memo-sync:"), lock=RedisLock(Dead()), ttl=60)
    def value(n: int) -> int:
        calls.append(n)
        return n * 2

    assert value(3) == 6
    assert value(3) == 6
    assert calls == [3, 3]  # no cache and no lease: each call computes


@pytest.mark.asyncio
async def test_amemoize_lock_computes_when_lease_store_is_down() -> None:
    calls: list[int] = []

    @amemoize(
        store=AsyncRedisStore(AsyncDead(), "memo-async:"),
        lock=AsyncRedisLock(AsyncDead()),
        ttl=60,
    )
    async def value(n: int) -> int:
        calls.append(n)
        return n * 2

    events = []
    with listening(events.append):
        assert await value(4) == await value(4) == 8
    assert calls == [4, 4]
    assert sum(event.fields.get("backend") == "lease" for event in events) == 1


def test_lease_allow_enters_degraded_without_release() -> None:
    lease = Lease("deg", backend=Dead(), on_backend_error="allow")
    with lease:
        assert lease.degraded is True
    assert lease.degraded is True
    with pytest.raises(ConnectionError), Lease("strict", backend=Dead()):
        pass


def test_shared_bulkhead_local_fallback_caps_concurrent_callers() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from python_wrap.errors import BulkheadFull

    bulkhead = Bulkhead(1, name="local-fallback", backend=Dead(), on_backend_error="local")
    with bulkhead:  # mark the backend unavailable before starting the concurrent callers
        pass
    batch = Barrier(8, timeout=5)

    def enter(_: int) -> bool:
        batch.wait()
        try:
            with bulkhead:
                batch.wait()
                return True
        except BulkheadFull:
            batch.wait()
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(enter, range(8))) == 1


def test_bulkhead_queue_error_uses_fallback() -> None:
    class QueueFails:
        """First attempt: the slot is busy. The attempt made while queued: store error."""

        def __init__(self) -> None:
            self.attempts = 0

        def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:
            self.attempts += 1
            if self.attempts == 1:
                return False
            raise ConnectionError("store down")

        def release(self, key: str, token: str) -> bool:
            raise ConnectionError("store down")

    backend = QueueFails()
    bulkhead = SharedBulkhead(
        1,
        backend=backend,
        name=f"bh-{uuid.uuid4().hex[:6]}",
        max_waiting=1,
        on_backend_error="local",
    )
    bulkhead.acquire()  # no ConnectionError escapes the queue attempt
    assert bulkhead.active == 1
    bulkhead.release()
    assert bulkhead.active == 0
    assert backend.attempts == 2

    strict = SharedBulkhead(
        1, backend=QueueFails(), name="bh-strict", max_waiting=1, on_backend_error="raise"
    )
    with pytest.raises(ConnectionError):
        strict.acquire()


def test_bulkhead_accepts_on_backend_error() -> None:
    bulkhead = Bulkhead(
        1,
        name="vendor",
        backend=Dead(),
        on_backend_error="allow",
        retry_backend_after=0.5,
    )
    assert bulkhead._shared is not None
    assert bulkhead._shared._monitor.mode == "allow"
    assert bulkhead._shared._monitor.retry_backend_after == 0.5
    with bulkhead:
        pass  # allowed without accounting
    with pytest.raises(ValueError):
        Bulkhead(1, name="vendor2", backend=Dead(), on_backend_error="nope")


def test_quota_remaining_and_reset_use_monitor() -> None:
    quota = Quota(10, name="q-local", client=Dead(), key="q-local", on_backend_error="local")
    events: list[Any] = []
    with listening(events.append):
        assert quota.take(3) == 7  # the local counter serves the call
        assert quota.remaining == 7  # store down: the local counter answers
        assert quota.remaining == 7
        quota.reset()
        assert quota.remaining == 10
    assert _names(events).count("backend.error") == 1

    strict = Quota(10, name="q-strict", client=Dead(), key="q-strict", on_backend_error="raise")
    with pytest.raises(ConnectionError):
        _ = strict.remaining
    with pytest.raises(ConnectionError):
        strict.reset()


@pytest.mark.parametrize("kind", ["cache", "tokens"])
def test_recovered_event_after_first_success(
    kind: str, failing_then_recovering_client: Any
) -> None:
    proxy = failing_then_recovering_client
    tag = uuid.uuid4().hex[:6]
    use: Callable[[], Any]
    if kind == "cache":
        dumps, loads = json_codec()
        store = RedisStore(proxy, f"rec-{tag}:", dumps=dumps, loads=loads, retry_backend_after=0)

        def use() -> Any:
            return store.get("k")

    else:
        window = RedisTokenWindow(proxy, f"rec-{tag}")
        window._monitor.retry_backend_after = 0

        def use() -> Any:
            return window.reserve(1, 100, 1.0)

    events: list[Any] = []
    with listening(events.append):
        use()  # healthy
        proxy.down = True
        use()  # the fallback answers; the failure is reported once
        proxy.down = False
        use()
        use()
    names = _names(events)
    assert names.count("backend.error") == 1
    assert names.count("backend.recovered") == 1


def test_raise_mode_logs_once_per_interval(caplog: pytest.LogCaptureFixture) -> None:
    breaker = CircuitBreaker(
        name=f"log-{uuid.uuid4().hex[:6]}",
        backend=RedisBreakerState(Dead()),
        on_backend_error="raise",
    )
    caplog.set_level(logging.WARNING)
    failures = 0
    for _ in range(1000):
        try:
            breaker.call(lambda: 1)
        except ConnectionError:
            failures += 1
    assert failures == 1000
    warnings = [r for r in caplog.records if "failed (ConnectionError)" in r.getMessage()]
    assert 1 <= len(warnings) <= 5


def test_mode_lookup_does_not_copy_config(monkeypatch: pytest.MonkeyPatch) -> None:
    import python_wrap.config as config

    calls = 0
    real = config.get_config

    def counting() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return real()

    monkeypatch.setattr(config, "get_config", counting)
    breaker = CircuitBreaker(name=f"mode-{uuid.uuid4().hex[:6]}", backend=RedisBreakerState(Dead()))
    for _ in range(100):
        assert breaker.call(lambda: 1) == 1
    assert calls == 0
