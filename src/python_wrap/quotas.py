"""Atomic Redis rate windows and explicit run budgets.

Provisional: may change in a minor release; target 0.5.0.
"""

from __future__ import annotations

import asyncio
import functools
import math
import uuid
from collections.abc import Callable
from typing import Any, TypeVar, cast

from python_wrap import _core, _fork
from python_wrap._backend import BackendMonitor
from python_wrap._runtime import name_digest, seconds, stable_digest
from python_wrap._scripts import Script
from python_wrap.errors import RateLimitExceeded

__all__ = ["AsyncRedisWindow", "Quota", "QuotaExhausted", "RedisWindow", "shared_rate_limit"]
F = TypeVar("F", bound=Callable[..., Any])


_QUOTA = """
local used=tonumber(redis.call('GET',KEYS[1]) or '0')
if used+tonumber(ARGV[1])>tonumber(ARGV[2]) then return -1 end
used=redis.call('INCRBY',KEYS[1],ARGV[1])
if tonumber(ARGV[3])>0 and redis.call('PTTL',KEYS[1])<0 then
 redis.call('PEXPIRE',KEYS[1],ARGV[3]) end
return tonumber(ARGV[2])-used
"""
_QUOTA_SCRIPT = Script(_QUOTA)


class QuotaExhausted(RuntimeError):
    """A named run quota has no remaining allowance."""


class Quota:
    """A thread-safe explicit run budget; optionally shared via a Redis counter.

    Redis quotas need a unique key per run, not one forever-growing global key. An
    optional TTL bounds retention; reset is an explicit administrative operation.
    """

    def __init__(
        self,
        limit: int,
        name: str = "quota",
        *,
        client: Any = None,
        key: str | None = None,
        ttl: float | str | None = None,
        on_backend_error: str | None = None,
        retry_backend_after: float = 1.0,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be nonnegative")
        if client is not None and limit > 2**53 - 1:
            raise ValueError("Redis quota limit exceeds exact Lua integer range")
        if key is not None and not key:
            raise ValueError("quota key must not be empty")
        self.limit, self.name, self.client = limit, name, client
        self.key = key or f"python-wrap:quota:{name}"
        self.ttl = None if ttl is None else seconds(ttl)
        self._used = 0
        self._lock = _fork.ForkSafeLock()
        self._monitor = (
            None
            if client is None
            else BackendMonitor("quota", name, on_backend_error, retry_backend_after)
        )

    def _take_local(self, amount: int) -> int:
        with self._lock:
            if self._used + amount > self.limit:
                raise QuotaExhausted(self.name)
            self._used += amount
            return self.limit - self._used

    def take(self, amount: int = 1) -> int:
        """Consume an amount atomically and return remaining allowance."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("amount must be nonnegative")
        if self.client is not None and amount > 2**53 - 1:
            raise ValueError("Redis quota amount exceeds exact Lua integer range")
        if self.client is None:
            return self._take_local(amount)
        assert self._monitor is not None
        monitor = self._monitor
        result = monitor.call(
            "take",
            lambda: int(
                _QUOTA_SCRIPT.run(
                    self.client,
                    1,
                    self.key,
                    amount,
                    self.limit,
                    0 if self.ttl is None else math.ceil(self.ttl * 1000),
                )
            ),
            lambda: self._take_local(amount) if monitor.mode == "local" else self.limit,
        )
        if result < 0:
            raise QuotaExhausted(self.name)
        return result

    @property
    def remaining(self) -> int:
        if self.client is None:
            with self._lock:
                used = self._used
        else:
            assert self._monitor is not None
            used = self._monitor.call(
                "remaining",
                lambda: int(self.client.get(self.key) or 0),
                self._fallback_used,
            )
        return max(0, self.limit - used)

    def _fallback_used(self) -> int:
        """Usage when the store is down: the local counter in "local" mode, else none."""
        assert self._monitor is not None
        if self._monitor.mode != "local":
            return 0
        with self._lock:
            return self._used

    def reset(self) -> None:
        if self.client is None:
            with self._lock:
                self._used = 0
            return

        def clear_local() -> None:
            with self._lock:
                self._used = 0

        assert self._monitor is not None
        self._monitor.call("reset", lambda: self.client.delete(self.key), clear_local)


_WINDOW = """
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
local horizon=now-tonumber(ARGV[2]); redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',horizon)
if redis.call('ZCARD',KEYS[1])>=tonumber(ARGV[1]) then
 local first=redis.call('ZRANGE',KEYS[1],0,0,'WITHSCORES')
 return math.max(1,tonumber(first[2])+tonumber(ARGV[2])-now)
end
redis.call('ZADD',KEYS[1],now,ARGV[3]); redis.call('PEXPIRE',KEYS[1],ARGV[2]); return 0
"""
_WINDOW_SCRIPT = Script(_WINDOW)


class _WindowConfig:
    def __init__(
        self,
        client: Any,
        key: str,
        *,
        calls: int,
        period: float | str,
        on_backend_error: str | None = None,
        retry_backend_after: float = 1.0,
    ) -> None:
        if isinstance(calls, bool) or not isinstance(calls, int) or calls < 1 or not key:
            raise ValueError("calls must be positive and key nonempty")
        if calls > 2**53 - 1:
            raise ValueError("Redis window capacity exceeds exact Lua integer range")
        self.client, self.key, self.calls = client, key, calls
        self.period = seconds(period)
        self._monitor = BackendMonitor("window", key, on_backend_error, retry_backend_after)
        self._local: Any = None

    def _fallback(self, key: Any) -> float:
        """Serve a call while the store is down: this process's own window, or admit."""
        if self._monitor.mode != "local":
            return 0.0
        if self._local is None:
            from python_wrap.ratelimit import _SlidingWindow

            self._local = _SlidingWindow(((self.calls, self.period),))
        return float(self._local.acquire(key))

    def _eval_args(self, key: Any) -> tuple[Any, ...]:
        """Script arguments after the script itself: numkeys, key, calls, period, member."""
        # Unkeyed windows keep the store key they have always had (the pickle digest of
        # None); caller-supplied keys use the stable encoding.
        suffix = name_digest(None) if key is None else stable_digest(key)
        return (
            1,
            self.key + ":" + suffix,
            self.calls,
            max(1, math.ceil(self.period * 1000)),
            uuid.uuid4().hex,
        )

    def _pattern(self) -> str:
        import re

        return re.sub(r"([\\*?\[\]])", r"\\\1", self.key + ":") + "*"

    def admit(self, key: Any = None) -> None:
        # Test-only forced admission; no backend write is needed when limits are bypassed.
        return None


class RedisWindow(_WindowConfig):
    """Atomic sliding-window admission using the Redis server's clock.

    Takes a synchronous ``redis.Redis``-compatible client. Async callers (`RateLimiter`,
    `shared_rate_limit`) run each round trip in a worker thread; use `AsyncRedisWindow`
    with a ``redis.asyncio`` client to stay on the event loop instead.
    """

    def acquire(self, key: Any = None) -> float:
        """Return zero when admitted, otherwise seconds until the oldest slot expires."""
        return self._monitor.call(
            "acquire",
            lambda: float(_WINDOW_SCRIPT.run(self.client, *self._eval_args(key))) / 1000,
            lambda: self._fallback(key),
        )

    def clear(self) -> None:
        """Delete every key of this window (all limiter keys)."""
        for key in self.client.scan_iter(match=self._pattern(), count=200):
            self.client.delete(key)


class AsyncRedisWindow(_WindowConfig):
    """`RedisWindow` for ``redis.asyncio`` clients: the round trip is awaited, not threaded.

    Same Lua script, keys and semantics as `RedisWindow`, so sync and async processes can
    share one window. Use it with `shared_rate_limit` or ``RateLimiter(backend=...)`` on
    ``async def`` functions; synchronous code needs `RedisWindow`. python-wrap never
    imports redis: pass any client with an awaitable ``eval``/``delete`` and an
    async-iterator ``scan_iter``.

    Example:
        ```python
        import asyncio

        from python_wrap.errors import RateLimitExceeded
        from python_wrap.quotas import AsyncRedisWindow, shared_rate_limit


        class FakeAsyncRedis:  # stands in for redis.asyncio.Redis in this example
            def __init__(self) -> None:
                self.calls = 0

            async def eval(self, *args: object) -> int:
                self.calls += 1
                return 0 if self.calls <= 2 else 500


        window = AsyncRedisWindow(FakeAsyncRedis(), "api", calls=2, period=1)


        @shared_rate_limit(window)
        async def call() -> str:
            return "ok"


        async def main() -> None:
            assert [await call(), await call()] == ["ok", "ok"]
            try:
                await call()
            except RateLimitExceeded as exc:
                assert exc.retry_after == 0.5


        asyncio.run(main())
        ```
    """

    async def acquire(self, key: Any = None) -> float:
        """Return zero when admitted, otherwise seconds until the oldest slot expires."""

        async def run() -> float:
            return float(await _WINDOW_SCRIPT.arun(self.client, *self._eval_args(key))) / 1000

        return await self._monitor.acall("acquire", run, lambda: self._fallback(key))

    async def clear(self) -> None:
        """Delete every key of this window (all limiter keys)."""
        async for key in self.client.scan_iter(match=self._pattern(), count=200):
            await self.client.delete(key)


def shared_rate_limit(
    backend: RedisWindow | AsyncRedisWindow, *, block: bool = False
) -> Callable[[F], F]:
    """Apply a shared Redis window to sync/async functions, respecting test overrides.

    With a `RedisWindow`, async functions run each Redis round trip in a worker thread.
    With an `AsyncRedisWindow` the round trip is awaited on the event loop; it can only
    decorate ``async def`` functions.

    Raises:
        TypeError: If an `AsyncRedisWindow` decorates a synchronous function.
    """

    async def acquire() -> float:
        if isinstance(backend, AsyncRedisWindow):
            return await backend.acquire()
        return await asyncio.to_thread(backend.acquire)

    def decorate(func: F) -> F:
        if _core.is_async(func):

            @functools.wraps(func)
            async def aw(*args: Any, **kw: Any) -> Any:
                while not _core.overrides.disable_rate_limits:
                    wait = await acquire()
                    if wait <= 0:
                        break
                    if not block or _core.no_block.get():
                        raise RateLimitExceeded("shared rate limit exceeded", retry_after=wait)
                    await asyncio.sleep(wait)
                return await func(*args, **kw)

            return cast(F, aw)

        if isinstance(backend, AsyncRedisWindow):
            raise TypeError(
                f"{_core.qualname(func)} is synchronous; AsyncRedisWindow needs async def "
                "functions (use RedisWindow for synchronous code)"
            )
        sync_backend = backend

        @functools.wraps(func)
        def sw(*args: Any, **kw: Any) -> Any:
            import time

            while not _core.overrides.disable_rate_limits:
                wait = sync_backend.acquire()
                if wait <= 0:
                    break
                if not block or _core.no_block.get():
                    raise RateLimitExceeded("shared rate limit exceeded", retry_after=wait)
                time.sleep(wait)
            return func(*args, **kw)

        return cast(F, sw)

    return decorate
