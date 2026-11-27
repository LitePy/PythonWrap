"""Breaker fast path: cached answers skip tasks, threads and store round trips."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from python_wrap.circuit import CircuitBreaker
from python_wrap.errors import CircuitOpenError
from python_wrap.shared import AsyncRedisBreakerState, RedisBreakerState
from python_wrap.testing import fake_clock


def row(state: str = "closed", admitted: int = 1, wait: int = 0, trial: int = 0) -> list[Any]:
    return [admitted, state, 1, trial, wait, 0, 0, 0, 0, 0, state]


class Store:
    """A sync Redis stand-in that records each breaker operation it is asked to run."""

    def __init__(self, answer: list[Any] | None = None) -> None:
        self.answer = answer or row()
        self.ops: list[str] = []

    def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        self.ops.append(args[3])  # keys first, then the operation
        return self.answer


class AsyncStore:
    """A redis.asyncio stand-in: the same bookkeeping, with an awaited ``eval``."""

    def __init__(self) -> None:
        self.answer = row()
        self.ops: list[str] = []

    async def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        await asyncio.sleep(0)
        self.ops.append(args[3])
        return self.answer


def test_async_closed_breaker_creates_no_tasks_when_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    created = 0

    def count(original: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            nonlocal created
            created += 1
            return original(*args, **kwargs)

        return wrapper

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "ensure_future", count(asyncio.ensure_future))
    monkeypatch.setattr(asyncio, "create_task", count(asyncio.create_task))
    with contextlib.suppress(AttributeError, TypeError):  # a C loop has no instance attribute
        monkeypatch.setattr(loop, "create_task", count(loop.create_task))

    async def work() -> None:
        store = AsyncStore()
        state = AsyncRedisBreakerState(store, state_ttl=1, flush_every=100_000)
        breaker = CircuitBreaker(name="async-hot", backend=state)

        async def ok() -> int:
            return 1

        for _ in range(1000):
            assert await breaker.call(ok) == 1
        assert len(store.ops) < 10

    try:
        with fake_clock():
            loop.run_until_complete(work())
    finally:
        loop.close()
    assert created < 10


def test_sync_client_in_async_code_uses_no_thread_when_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = 0

    def counting_to_thread(*args: Any, **kwargs: Any) -> Any:
        nonlocal threads
        threads += 1
        raise AssertionError("asyncio.to_thread must not run for a cached breaker")

    store = Store()
    state = RedisBreakerState(store, state_ttl=1, flush_every=100_000)
    breaker = CircuitBreaker(name="sync-client", backend=state)
    with fake_clock():
        breaker.call(lambda: 1)  # warm the cache from sync code, before any loop runs
        monkeypatch.setattr(asyncio, "to_thread", counting_to_thread)

        async def ok() -> int:
            return 1

        async def work() -> None:
            for _ in range(1000):
                assert await breaker.call(ok) == 1

        asyncio.run(work())
    assert threads == 0


def test_open_state_rejects_locally_until_recovery() -> None:
    store = Store(row("open", admitted=0, wait=1000))
    breaker = CircuitBreaker(name="open-local", backend=RedisBreakerState(store, state_ttl=10))
    with fake_clock() as clock:
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: 1)  # the store answers and the open state is cached
        commands = len(store.ops)
        for _ in range(100):
            with pytest.raises(CircuitOpenError) as info:
                breaker.call(lambda: 1)
        assert len(store.ops) == commands  # served locally
        assert 0 < info.value.retry_after <= 1.0
        store.answer = row("closed")  # recovery: the cached rejection expires
        clock.advance(1.5)
        assert breaker.call(lambda: 7) == 7
        assert store.ops[-1] == "admit"


def test_open_cache_bounded_by_state_ttl_multiple() -> None:
    store = Store(row("open", admitted=0, wait=60_000))  # the store says a minute
    state = RedisBreakerState(store, state_ttl=0.1)  # so the cache keeps at most 0.5 s
    breaker = CircuitBreaker(name="bounded", backend=state)
    with fake_clock() as clock:
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: 1)
        clock.advance(0.4)
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: 1)
        assert store.ops == ["admit"]  # still local
        store.answer = row("closed")  # another process reset the breaker
        clock.advance(0.2)
        assert breaker.call(lambda: 1) == 1  # the bound expired: the store is asked again
        assert store.ops == ["admit", "admit"]


def test_half_open_is_not_cached() -> None:
    store = Store(row("half_open", trial=1))
    state = RedisBreakerState(store, state_ttl=10)
    breaker = CircuitBreaker(name="probe", backend=state)
    with fake_clock():
        breaker.call(lambda: 1)
        breaker.call(lambda: 1)
        assert store.ops.count("admit") == 2  # every admission to half-open reaches the store


def test_reset_overwrites_cached_open() -> None:
    store = Store(row("open", admitted=0, wait=60_000))
    breaker = CircuitBreaker(name="reset-open", backend=RedisBreakerState(store, state_ttl=10))
    with fake_clock():
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: 1)
        store.answer = row("closed")
        breaker.reset()
        assert store.ops[-1] == "reset"  # never answered from the cache
        before = len(store.ops)
        for _ in range(10):
            assert breaker.call(lambda: 1) == 1
        assert len(store.ops) == before  # the closed answer replaced the cached open one
