"""0.4.1 regressions: caller errors are not store outages, and a finished call keeps its result."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, NamedTuple

import pytest

from python_wrap import events
from python_wrap._runtime import cache_key_of
from python_wrap.caching import memoize
from python_wrap.circuit import CircuitBreaker
from python_wrap.shared import RedisBreakerState
from python_wrap.stores import RedisStore, json_codec


class FakeRedis:
    """A dict-backed client that counts calls and can be switched to fail."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.calls = 0
        self.fail = False

    def _tick(self) -> None:
        self.calls += 1
        if self.fail:
            raise ConnectionError("store down")

    def get(self, key: str) -> bytes | None:
        self._tick()
        return self.data.get(key)

    def set(self, key: str, value: bytes, px: int | None = None) -> None:
        self._tick()
        self.data[key] = value

    def delete(self, key: str) -> int:
        self._tick()
        return int(self.data.pop(key, None) is not None)


class Scope(NamedTuple):
    tenant: str
    region: str


def _store(client: FakeRedis, prefix: str = "t:") -> RedisStore:
    return RedisStore(client, prefix, dumps=json_codec()[0], loads=json_codec()[1])


# --- Gap 1: key and codec errors are not counted as a store outage -----------------


def test_unstable_key_raises_and_leaves_store_healthy() -> None:
    client = FakeRedis()
    store = _store(client, "g1-key:")
    seen: list[str] = []
    with events.listening(lambda e: seen.append(e.name)):
        with pytest.raises(TypeError):
            store.get(object())
        with pytest.raises(TypeError):
            store.set(object(), "v", None)
    assert "backend.error" not in seen
    assert client.calls == 0
    assert store._monitor.degraded is False


def test_memoize_over_redis_store_raises_for_unstable_argument() -> None:
    client = FakeRedis()

    @memoize(store=_store(client, "g1-memo:"), ttl=60)
    def load(item: object) -> int:
        return 1

    seen: list[str] = []
    with events.listening(lambda e: seen.append(e.name)), pytest.raises(TypeError):
        load(object())
    assert "backend.error" not in seen


def test_named_tuple_key_is_stable_across_hash_seeds() -> None:
    snippet = (
        "from typing import NamedTuple\n"
        "from python_wrap._runtime import cache_key_of\n"
        "class Scope(NamedTuple):\n"
        "    tenant: str\n"
        "    region: str\n"
        "print(cache_key_of(Scope('a', 'b')))\n"
    )
    outputs = set()
    for seed in ("1", "99"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        out = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        outputs.add(out)
    assert len(outputs) == 1


def test_named_tuple_and_plain_tuple_do_not_collide() -> None:
    assert cache_key_of(Scope("a", "b")) != cache_key_of(("a", "b"))


def test_str_and_int_subclasses_encode_like_their_base() -> None:
    class Name(str):
        pass

    class Count(int):
        pass

    assert cache_key_of(Name("x")) == cache_key_of("x")
    assert cache_key_of(Count(3)) == cache_key_of(3)


def test_negative_zero_and_zero_share_a_key() -> None:
    assert cache_key_of(-0.0) == cache_key_of(0.0)


def test_cache_key_hook_is_used() -> None:
    class Account:
        def __init__(self, ident: int) -> None:
            self.id = ident

        def __cache_key__(self) -> tuple[str, int]:
            return ("account", self.id)

    assert cache_key_of(Account(7)) == cache_key_of(Account(7))
    assert cache_key_of(Account(7)) != cache_key_of(Account(8))


def test_undecodable_entry_is_a_miss_and_store_stays_up() -> None:
    client = FakeRedis()
    store = _store(client, "g1-decode:")
    store.set("a", {"x": 1}, None)
    store.set("b", {"y": 2}, None)
    for key in list(client.data):
        client.data[key] = b"\x00not json"
    seen: list[str] = []
    with events.listening(lambda e: seen.append(e.name)):
        assert store.get("a") is None
        assert store.get("b") is None
    assert "backend.error" not in seen
    assert store._monitor.degraded is False
    assert client.calls == 4  # two gets, each reached the store


def test_dumps_error_propagates() -> None:
    client = FakeRedis()
    store = _store(client, "g1-dumps:")
    with pytest.raises(TypeError):
        store.set("k", {1, 2}, None)  # json cannot encode a set
    assert client.calls == 0


def test_async_store_decode_is_a_miss() -> None:
    import asyncio

    from python_wrap.async_cache import AsyncRedisStore

    class AsyncFake:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}
            self.gets = 0

        async def get(self, key: str) -> bytes | None:
            self.gets += 1
            return self.data.get(key)

    client = AsyncFake()
    store = AsyncRedisStore(client, "p:", dumps=json_codec()[0], loads=json_codec()[1])
    client.data[store._key("x")] = b"\x00bad"
    seen: list[str] = []

    async def run() -> Any:
        with events.listening(lambda e: seen.append(e.name)):
            return await store.get("x")

    assert asyncio.run(run()) is None
    assert client.gets == 1
    assert "backend.error" not in seen
    assert store._monitor.degraded is False


# --- Gap 2: a store error after a successful call keeps the result ----------------


class _StoreStub:
    """A breaker backend whose admission and bookkeeping never reach a real store.

    The breaker's admission and settlement are patched per test, so the only code under
    test is what runs after the wrapped function returns.
    """

    def eval(self, *args: object) -> object:
        raise ConnectionError("not reached: admission is patched")

    evalsha = eval
    get = eval


def _breaker_with_failing_bookkeeping(name: str, monkeypatch: pytest.MonkeyPatch) -> CircuitBreaker:
    breaker = CircuitBreaker(name=name, backend=RedisBreakerState(_StoreStub(), state_ttl=0))
    monkeypatch.setattr(breaker, "_acquire", lambda: (0, False))

    def bookkeeping_fails(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("bookkeeping store error")

    monkeypatch.setattr(breaker, "_success", bookkeeping_fails)
    return breaker


def test_store_error_after_success_returns_result_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    breaker = _breaker_with_failing_bookkeeping("g2-sync", monkeypatch)
    runs: list[int] = []

    @breaker
    def pay() -> str:
        runs.append(1)
        return "paid"

    seen: list[str] = []
    with events.listening(lambda e: seen.append(e.name)):
        assert pay() == "paid"
    assert runs == [1]


def test_store_error_after_success_returns_result_async(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    breaker = _breaker_with_failing_bookkeeping("g2-async", monkeypatch)
    runs: list[int] = []

    @breaker
    async def send() -> str:
        runs.append(1)
        return "sent"

    assert asyncio.run(send()) == "sent"
    assert runs == [1]


# --- Gap 10: hinted waits get jitter on top and a floor for zero ------------------


def test_hint_gets_jitter_and_stays_a_lower_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    retry_mod = importlib.import_module("python_wrap.retry")
    monkeypatch.setattr(retry_mod, "HINT_JITTER", 0.1)
    waits = [retry_mod._hinted(10.0, 1000.0) for _ in range(500)]
    assert all(10.0 <= wait <= 11.0 for wait in waits)
    assert max(waits) - min(waits) > 0.5  # the waits are actually spread out


def test_zero_hint_is_floored_and_cap_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    retry_mod = importlib.import_module("python_wrap.retry")
    monkeypatch.setattr(retry_mod, "HINT_JITTER", 0.0)
    assert retry_mod._hinted(0.0, 1000.0) == retry_mod.HINT_FLOOR
    monkeypatch.setattr(retry_mod, "HINT_JITTER", 0.1)
    assert retry_mod._hinted(500.0, 30.0) == 30.0
