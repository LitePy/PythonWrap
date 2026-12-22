"""Shadow mode: report what a guard would reject, and reject nothing."""

from __future__ import annotations

import asyncio

import pytest

from python_wrap.bulkhead import Bulkhead
from python_wrap.circuit import CircuitBreaker, CircuitState
from python_wrap.concurrency import RateLimiter
from python_wrap.events import Event, listening


def names(events: list[Event]) -> list[str]:
    return [e.name for e in events]


def test_breaker_shadow_runs_the_call_and_reports() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60, shadow=True, name="s")

    @breaker
    def work(fail: bool) -> str:
        if fail:
            raise ConnectionError("down")
        return "ok"

    events: list[Event] = []
    with listening(events.append):
        with pytest.raises(ConnectionError):
            work(True)
        assert breaker.state is CircuitState.OPEN
        assert work(False) == "ok"  # open, but shadowed: the call ran
    assert "circuit.would_reject" in names(events)
    assert "circuit.rejected" not in names(events)
    assert breaker.stats.rejected == 0
    assert breaker.state is CircuitState.OPEN  # the shadowed success did not close it


def test_breaker_shadow_async() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60, shadow=True, name="sa")

    @breaker
    async def work(fail: bool) -> str:
        if fail:
            raise ConnectionError("down")
        return "ok"

    async def main() -> None:
        with pytest.raises(ConnectionError):
            await work(True)
        assert await work(False) == "ok"

    events: list[Event] = []
    with listening(events.append):
        asyncio.run(main())
    assert names(events).count("circuit.would_reject") == 1


def test_breaker_enforces_without_shadow() -> None:
    from python_wrap.errors import CircuitOpenError

    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60, name="e")

    @breaker
    def work() -> None:
        raise ConnectionError

    with pytest.raises(ConnectionError):
        work()
    with pytest.raises(CircuitOpenError):
        work()


def test_rate_limiter_shadow_never_rejects_or_waits() -> None:
    limiter = RateLimiter(1, 60.0, shadow=True, block=True, name="r")
    events: list[Event] = []
    with listening(events.append):
        assert [limiter.try_acquire() for _ in range(3)] == [True, True, True]

        @limiter
        def work() -> str:
            return "ok"

        assert work() == "ok"
    assert names(events).count("rate_limit.would_reject") >= 3
    assert "rate_limit.rejected" not in names(events)


def test_rate_limiter_shadow_async() -> None:
    limiter = RateLimiter(1, 60.0, shadow=True, name="ra")

    @limiter
    async def work() -> str:
        return "ok"

    async def main() -> list[str]:
        return [await work() for _ in range(3)]

    events: list[Event] = []
    with listening(events.append):
        assert asyncio.run(main()) == ["ok"] * 3
    assert names(events).count("rate_limit.would_reject") == 2


def test_bulkhead_shadow_overflows_and_releases_cleanly() -> None:
    pool = Bulkhead(1, max_waiting=0, shadow=True, name="b")
    events: list[Event] = []
    with listening(events.append):
        with pool:
            with pool:  # full: overflows instead of raising
                assert pool.active == 2
            assert pool.active == 1
        assert pool.active == 0
        with pool:  # the real permit was kept intact: a fresh call takes it
            assert pool.active == 1
    assert names(events).count("bulkhead.would_reject") == 1


def test_bulkhead_shadow_async() -> None:
    pool = Bulkhead(1, max_waiting=0, shadow=True, name="ba")

    async def main() -> None:
        async with pool, pool:
            assert pool.active == 2
        assert pool.active == 0

    events: list[Event] = []
    with listening(events.append):
        asyncio.run(main())
    assert names(events).count("bulkhead.would_reject") == 1


def test_bulkhead_shadow_rejects_a_shared_backend() -> None:
    with pytest.raises(ValueError, match="shadow"):
        Bulkhead(1, shadow=True, name="x", backend=object())
