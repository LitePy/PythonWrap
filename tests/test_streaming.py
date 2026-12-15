"""Tests for python_wrap.streaming."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from python_wrap.deadline import deadline
from python_wrap.errors import TimeoutExpired
from python_wrap.streaming import iter_timeout, retry_iter
from python_wrap.testing import fast_mode


def slow_gen(delays: list[float], closed: list[bool]) -> Iterator[int]:
    try:
        for i, d in enumerate(delays):
            time.sleep(d)
            yield i
    finally:
        closed.append(True)


async def slow_agen(delays: list[float], closed: list[bool]) -> AsyncIterator[int]:
    try:
        for i, d in enumerate(delays):
            await asyncio.sleep(d)
            yield i
    finally:
        closed.append(True)


# ---------------------------------------------------------------- iter_timeout (sync)


def test_sync_ok_and_validation() -> None:
    assert list(iter_timeout([1, 2, 3], first_item=1, item_gap=1, total=5)) == [1, 2, 3]
    for bad in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            iter_timeout([1], total=bad)  # type: ignore[arg-type]


def test_sync_first_item_timeout_closes() -> None:
    closed: list[bool] = []
    gate = threading.Event()

    def g() -> Iterator[int]:
        try:
            gate.wait(2)
            yield 1
        finally:
            closed.append(True)

    with pytest.raises(TimeoutExpired):
        list(iter_timeout(g(), first_item=0.05))
    gate.set()
    for _ in range(100):
        if closed:
            break
        time.sleep(0.01)
    assert closed == [True]


def test_sync_item_gap_timeout() -> None:
    closed: list[bool] = []
    it = iter_timeout(slow_gen([0, 0.3], closed), item_gap=0.05)
    assert next(it) == 0
    with pytest.raises(TimeoutExpired):
        next(it)


def test_sync_total_timeout() -> None:
    closed: list[bool] = []
    with pytest.raises(TimeoutExpired):
        list(iter_timeout(slow_gen([0.04] * 20, closed), total=0.15))
    for _ in range(100):  # the worker may still be finishing its last next()
        if closed:
            break
        time.sleep(0.01)
    assert closed == [True]


def test_sync_deadline_applies() -> None:
    with deadline(0.1), pytest.raises(TimeoutExpired):
        list(iter_timeout(slow_gen([0.04] * 20, [])))


def test_sync_early_exit_closes_and_errors_propagate() -> None:
    closed: list[bool] = []
    it = iter_timeout(slow_gen([0, 0, 0], closed), total=5)
    assert next(it) == 0
    it.close()  # type: ignore[attr-defined]
    assert closed == [True]

    def bad() -> Iterator[int]:
        yield 1
        raise KeyError("x")

    with pytest.raises(KeyError):
        list(iter_timeout(bad(), total=5))


def test_sync_decorator() -> None:
    @iter_timeout(item_gap=0.05)
    def g() -> Iterator[int]:
        yield 1
        time.sleep(0.3)
        yield 2

    it = g()
    assert next(it) == 1
    with pytest.raises(TimeoutExpired):
        next(it)

    @iter_timeout
    def plain() -> Iterator[int]:
        yield 7

    assert list(plain()) == [7]
    with pytest.raises(TypeError):
        iter_timeout(42)  # type: ignore[call-overload]


# --------------------------------------------------------------- iter_timeout (async)


async def test_async_ok_and_first_item() -> None:
    closed: list[bool] = []
    assert [x async for x in iter_timeout(slow_agen([0, 0], closed), total=5)] == [0, 1]
    assert closed == [True]
    closed.clear()
    with pytest.raises(TimeoutExpired):
        async for _ in iter_timeout(slow_agen([1], closed), first_item=0.05):
            pass
    assert closed == [True]


async def test_async_item_gap_and_total() -> None:
    closed: list[bool] = []
    with pytest.raises(TimeoutExpired):
        async for _ in iter_timeout(slow_agen([0, 1], closed), item_gap=0.05):
            pass
    assert closed == [True]
    closed.clear()
    with pytest.raises(TimeoutExpired):
        async for _ in iter_timeout(slow_agen([0.04] * 20, closed), total=0.15):
            pass
    assert closed == [True]


async def test_async_early_exit_aclose_and_decorator() -> None:
    closed: list[bool] = []
    it = iter_timeout(slow_agen([0, 0, 0], closed), total=5)
    assert await it.__anext__() == 0
    await it.aclose()  # type: ignore[attr-defined]
    assert closed == [True]

    @iter_timeout(item_gap=0.05)
    async def g() -> AsyncIterator[int]:
        yield 1
        await asyncio.sleep(1)
        yield 2

    got: list[int] = []
    with pytest.raises(TimeoutExpired):
        async for x in g():
            got.append(x)
    assert got == [1]


async def test_async_deadline_applies() -> None:
    with deadline(0.1), pytest.raises(TimeoutExpired):
        async for _ in iter_timeout(slow_agen([0.04] * 20, [])):
            pass


# ------------------------------------------------------------------------ retry_iter


def test_retry_iter_sync_before_first() -> None:
    calls = []

    @retry_iter(max_attempts=3, delay=60)
    def g() -> Iterator[int]:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError
        yield 1
        yield 2

    with fast_mode():
        assert list(g()) == [1, 2]
    assert len(calls) == 3


def test_retry_iter_sync_midstream_propagates_by_default() -> None:
    calls = []

    @retry_iter(delay=0)
    def g() -> Iterator[int]:
        calls.append(1)
        yield 1
        raise ConnectionError

    out: list[int] = []
    with fast_mode(), pytest.raises(ConnectionError):
        for x in g():
            out.append(x)
    assert out == [1] and len(calls) == 1


def test_retry_iter_sync_restart_midstream_and_exhaustion() -> None:
    calls = []

    @retry_iter(max_attempts=3, delay=0, before_first_only=False)
    def g() -> Iterator[int]:
        calls.append(1)
        yield len(calls)
        raise ConnectionError

    out: list[int] = []
    with fast_mode(), pytest.raises(ConnectionError):
        for x in g():
            out.append(x)
    assert out == [1, 2, 3]


def test_retry_iter_sync_non_matching_and_retry_if() -> None:
    calls = []

    @retry_iter(on=ConnectionError, delay=0)
    def g() -> Iterator[int]:
        calls.append(1)
        raise ValueError
        yield 1

    with fast_mode(), pytest.raises(ValueError):
        list(g())
    assert len(calls) == 1

    calls.clear()

    @retry_iter(delay=0, retry_if=lambda e: "again" in str(e))
    def h() -> Iterator[int]:
        calls.append(1)
        raise RuntimeError("stop" if len(calls) > 1 else "again")
        yield 1

    with fast_mode(), pytest.raises(RuntimeError, match="stop"):
        list(h())
    assert len(calls) == 2


def test_retry_iter_direct_validation_and_close() -> None:
    with pytest.raises(ValueError):
        retry_iter(max_attempts=0)
    with pytest.raises(TypeError):
        retry_iter(lambda: 1)
    closed: list[bool] = []

    def g() -> Iterator[int]:
        try:
            yield 1
            yield 2
        finally:
            closed.append(True)

    it = retry_iter(g)()
    assert next(it) == 1
    it.close()
    assert closed == [True]


async def test_retry_iter_async() -> None:
    calls = []

    @retry_iter(max_attempts=3, delay=60)
    async def g() -> AsyncIterator[int]:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError
        yield 1

    with fast_mode():
        assert [x async for x in g()] == [1]
    assert len(calls) == 3


async def test_retry_iter_async_midstream_modes() -> None:
    calls: list[int] = []

    async def source() -> AsyncIterator[int]:
        calls.append(1)
        yield len(calls)
        raise ConnectionError

    out: list[int] = []
    with fast_mode(), pytest.raises(ConnectionError):
        async for x in retry_iter(source, delay=0)():
            out.append(x)
    assert out == [1]

    calls.clear()
    out.clear()
    with fast_mode(), pytest.raises(ConnectionError):
        async for x in retry_iter(source, delay=0, before_first_only=False)():
            out.append(x)
    assert out == [1, 2, 3]


async def test_retry_iter_async_non_matching() -> None:
    @retry_iter(on=ConnectionError, delay=0)
    async def g() -> AsyncIterator[Any]:
        raise ValueError
        yield

    with fast_mode(), pytest.raises(ValueError):
        async for _ in g():
            pass
