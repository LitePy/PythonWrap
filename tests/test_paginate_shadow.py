"""Tests for paginate / apaginate and shadow_call."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

from python_wrap import _core
from python_wrap.errors import PythonWrapError, TimeoutExpired
from python_wrap.retry import retry
from python_wrap.shadow import ShadowDiff, shadow_call
from python_wrap.streaming import apaginate, paginate
from python_wrap.testing import fast_mode

DATA: dict[Any, tuple[list[int], Any]] = {
    None: ([1, 2], "a"),
    "a": ([3, 4], "b"),
    "b": ([5], None),
}


def fetch(cursor: Any) -> tuple[list[int], Any]:
    return DATA[cursor]


async def afetch(cursor: Any) -> tuple[list[int], Any]:
    return DATA[cursor]


def test_paginate_items_and_pages() -> None:
    assert list(paginate(fetch, next_cursor=lambda p: p[1], items=lambda p: p[0])) == [
        1,
        2,
        3,
        4,
        5,
    ]
    assert len(list(paginate(fetch, next_cursor=lambda p: p[1]))) == 3


def test_paginate_max_pages_and_validation() -> None:
    out = list(paginate(fetch, next_cursor=lambda p: p[1], items=lambda p: p[0], max_pages=2))
    assert out == [1, 2, 3, 4]
    with pytest.raises(ValueError):
        paginate(fetch, next_cursor=lambda p: p[1], max_pages=0)


def test_paginate_cycle() -> None:
    with pytest.raises(PythonWrapError, match="repeated"):
        list(paginate(lambda c: "x", next_cursor=lambda p: "loop"))
    pages = paginate(lambda c: "x", next_cursor=lambda p: "loop", detect_cycles=False, max_pages=4)
    assert len(list(pages)) == 4


def test_paginate_with_retry() -> None:
    calls = {"n": 0}

    @retry(max_attempts=3, on=ValueError)
    def flaky(cursor: Any) -> tuple[list[int], Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("boom")
        return DATA[cursor]

    with fast_mode():
        out = list(paginate(flaky, next_cursor=lambda p: p[1], items=lambda p: p[0]))
    assert out == [1, 2, 3, 4, 5]


def test_paginate_timeouts() -> None:
    def slow(cursor: Any) -> tuple[list[int], Any]:
        time.sleep(0.5)
        return DATA[cursor]

    with pytest.raises(TimeoutExpired):
        list(paginate(slow, next_cursor=lambda p: p[1], page_timeout=0.05))
    with pytest.raises(TimeoutExpired):
        list(paginate(slow, next_cursor=lambda p: p[1], total_timeout=0.05))
    assert (
        len(list(paginate(fetch, next_cursor=lambda p: p[1], page_timeout=5, total_timeout=5))) == 3
    )


async def test_apaginate() -> None:
    got = [i async for i in apaginate(afetch, next_cursor=lambda p: p[1], items=lambda p: p[0])]
    assert got == [1, 2, 3, 4, 5]
    pages = [p async for p in apaginate(afetch, next_cursor=lambda p: p[1], max_pages=1)]
    assert pages == [DATA[None]]


async def test_apaginate_cycle_retry_timeout() -> None:
    async def loop(cursor: Any) -> str:
        return "x"

    with pytest.raises(PythonWrapError):
        [p async for p in apaginate(loop, next_cursor=lambda p: "same")]

    n = {"c": 0}

    @retry(max_attempts=3, on=ValueError)
    async def flaky(cursor: Any) -> tuple[list[int], Any]:
        n["c"] += 1
        if n["c"] == 1:
            raise ValueError
        return DATA[cursor]

    with fast_mode():
        assert len([p async for p in apaginate(flaky, next_cursor=lambda p: p[1])]) == 3

    async def slow(cursor: Any) -> tuple[list[int], Any]:
        await asyncio.sleep(0.5)
        return DATA[cursor]

    with pytest.raises(TimeoutExpired):
        [p async for p in apaginate(slow, next_cursor=lambda p: p[1], page_timeout=0.05)]


def test_shadow_sync_match_and_events() -> None:
    events: list[str] = []
    _core.listeners.append(lambda e: events.append(e.name))
    try:
        f = shadow_call(lambda x: x + 1, lambda x: x + 1)
        assert f(1) == 2
        assert f.wait(5)  # type: ignore[attr-defined]
    finally:
        _core.listeners.pop()
    assert events == ["shadow.matched"]


def test_shadow_sync_mismatch_error_and_compare() -> None:
    diffs: list[ShadowDiff] = []

    def bad(x: int) -> int:
        raise RuntimeError("nope")

    f = shadow_call(lambda x: x, lambda x: x + 1, on_diff=diffs.append)
    g = shadow_call(lambda x: x, bad, on_diff=diffs.append)
    h = shadow_call(lambda x: x, lambda x: x + 1, compare=lambda a, b: True, on_diff=diffs.append)
    assert (f(1), g(1), h(1)) == (1, 1, 1)
    for w in (f, g, h):
        assert w.wait(5)  # type: ignore[attr-defined]
    assert len(diffs) == 2
    mismatch = next(d for d in diffs if d.candidate_error is None)
    assert (mismatch.primary_result, mismatch.candidate_result, mismatch.matched) == (1, 2, False)
    assert isinstance(next(d for d in diffs if d.candidate_error).candidate_error, RuntimeError)


def test_shadow_sync_sampling_timeout_and_on_diff_failure() -> None:
    seen: list[int] = []
    never = shadow_call(lambda x: x, lambda x: seen.append(x), sample=0.0)
    always = shadow_call(lambda x: x, lambda x: seen.append(x), sample=1.0)
    never(1)
    always(2)
    assert always.wait(5)  # type: ignore[attr-defined]
    assert seen == [2]

    diffs: list[ShadowDiff] = []
    slow = shadow_call(lambda: 7, lambda: time.sleep(0.5), timeout=0.05, on_diff=diffs.append)
    assert slow() == 7
    assert slow.wait(5)  # type: ignore[attr-defined]
    assert isinstance(diffs[0].candidate_error, TimeoutError)

    def boom(d: ShadowDiff) -> None:
        raise RuntimeError

    f = shadow_call(lambda: 1, lambda: 2, on_diff=boom)
    assert f() == 1
    assert f.wait(5)  # type: ignore[attr-defined]


def test_shadow_primary_error_propagates_and_validation() -> None:
    def p() -> None:
        raise KeyError("p")

    with pytest.raises(KeyError):
        shadow_call(p, lambda: None)()
    with pytest.raises(ValueError):
        shadow_call(p, p, sample=1.5)
    with pytest.raises(ValueError):
        shadow_call(p, p, max_concurrent=0)


def test_shadow_max_concurrent_skips() -> None:
    gate = threading.Event()
    ran: list[int] = []

    def cand(x: int) -> None:
        gate.wait(5)
        ran.append(x)

    f = shadow_call(lambda x: x, cand, max_concurrent=1)
    f(1)
    f(2)  # skipped: slot busy
    gate.set()
    assert f.wait(5)  # type: ignore[attr-defined]
    assert ran == [1]


async def test_shadow_async() -> None:
    diffs: list[ShadowDiff] = []

    async def prim(x: int) -> int:
        return x

    async def cand(x: int) -> int:
        return x + 1

    async def bad(x: int) -> int:
        raise RuntimeError

    async def slow(x: int) -> int:
        await asyncio.sleep(0.5)
        return x

    f = shadow_call(prim, cand, on_diff=diffs.append)
    g = shadow_call(prim, bad, on_diff=diffs.append)
    h = shadow_call(prim, slow, timeout=0.05, on_diff=diffs.append)
    ok = shadow_call(prim, prim, on_diff=diffs.append)
    z = shadow_call(prim, cand, sample=0.0, on_diff=diffs.append)
    assert [await w(1) for w in (f, g, h, ok, z)] == [1] * 5
    for w in (f, g, h, ok, z):
        await w.await_pending()  # type: ignore[attr-defined]
    assert len(diffs) == 3
    assert {type(d.candidate_error) for d in diffs} == {type(None), RuntimeError, TimeoutError}
