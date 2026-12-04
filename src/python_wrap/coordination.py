"""Local and distributed owner-checked leases and single-instance decorators.

Provisional: may change in a minor release.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import heapq
import inspect
import logging
import math
import os
import random
import threading
import uuid
from collections.abc import Callable
from typing import Any, TypeVar, cast

from python_wrap import _core, _fork
from python_wrap._backend import BackendMonitor
from python_wrap._runtime import call_key, seconds
from python_wrap._scripts import Script

__all__ = [
    "AlreadyRunning",
    "AsyncRedisLock",
    "AsyncRedisSemaphore",
    "Lease",
    "LeaseLost",
    "LocalLease",
    "PgAdvisoryLock",
    "RedisLock",
    "RedisSemaphore",
    "SqlAppLock",
    "single_instance",
]
F = TypeVar("F", bound=Callable[..., Any])


class AlreadyRunning(RuntimeError):
    """The requested lease could not be acquired."""


class LeaseLost(RuntimeError):
    """A lease expired or could not be renewed while work was running."""


class LocalLease:
    """In-process leases; concurrent acquisition and renewal are owner-checked."""

    def __init__(self) -> None:
        self._lock = _fork.ForkSafeLock()
        self._entries: dict[str, dict[str, float]] = {}
        _fork.register(self)

    def _reset_after_fork(self) -> None:
        self._entries.clear()

    def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:
        _validate_request(key, token, ttl, limit)
        with self._lock:
            now = _core.monotonic()
            entries = self._entries.setdefault(key, {})
            for old in list(entries):
                if entries[old] <= now:
                    del entries[old]
            if token not in entries and len(entries) >= limit:
                return False
            entries[token] = now + ttl
            return True

    def renew(self, key: str, token: str, ttl: float) -> bool:
        _validate_request(key, token, ttl, 1)
        with self._lock:
            entries = self._entries.get(key, {})
            if entries.get(token, 0) <= _core.monotonic():
                return False
            entries[token] = _core.monotonic() + ttl
            return True

    def release(self, key: str, token: str) -> bool:
        with self._lock:
            entries = self._entries.get(key, {})
            expires = entries.pop(token, None)
            if not entries:
                self._entries.pop(key, None)
            return expires is not None and expires > _core.monotonic()

    def held(self, key: str) -> bool:
        """True while any owner's lease on ``key`` has not expired."""
        with self._lock:
            now = _core.monotonic()
            return any(expires > now for expires in self._entries.get(key, {}).values())


def _held_sync(backend: Any, key: str) -> bool:
    """Whether the backend reports the lease held. False if unsupported or unavailable."""
    held = getattr(backend, "held", None)
    if held is None:
        return False
    try:
        return bool(held(key))
    except Exception:
        return False


async def _held_async(backend: Any, key: str) -> bool:
    """Awaitable `_held_sync` for async backends (sync ones are accepted too)."""
    held = getattr(backend, "held", None)
    if held is None:
        return False
    try:
        result = held(key)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)
    except Exception:
        return False


def _validate_request(key: str, token: str, ttl: float, limit: int) -> None:
    if not isinstance(key, str) or not key or not isinstance(token, str) or not token:
        raise ValueError("lease key and token must be nonempty strings")
    seconds(ttl)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("lease capacity must be a positive integer")


_LEASE = """
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
local op=ARGV[1]; local token=ARGV[2]; local ttl=tonumber(ARGV[3]); local limit=tonumber(ARGV[4])
if op=='release' then return redis.call('ZREM',KEYS[1],token) end
if op=='held' then return redis.call('ZCARD',KEYS[1]) end
if op=='renew' then
 if not redis.call('ZSCORE',KEYS[1],token) then return 0 end
elseif not redis.call('ZSCORE',KEYS[1],token) and redis.call('ZCARD',KEYS[1])>=limit then
 return 0 end
redis.call('ZADD',KEYS[1],now+ttl,token)
local last=redis.call('ZRANGE',KEYS[1],-1,-1,'WITHSCORES')
redis.call('PEXPIRE',KEYS[1],math.max(1,tonumber(last[2])-now))
return 1
"""
_LEASE_SCRIPT = Script(_LEASE)


class RedisLock:
    """Redis-server-clock leases, acquired/renewed/released atomically with Lua.

    Each acquisition has a unique token. Expired owners cannot release a successor's
    lease. A finite lease cannot guarantee exactly-once side effects after expiry.
    """

    def __init__(self, client: Any, prefix: str = "python-wrap:lease:") -> None:
        if not prefix:
            raise ValueError("prefix must not be empty")
        self.client, self.prefix = client, prefix

    def _call(self, op: str, key: str, token: str, ttl: float, limit: int = 1) -> bool:
        _validate_request(key, token, ttl, limit)
        return bool(
            _LEASE_SCRIPT.run(
                self.client, 1, self.prefix + key, op, token, max(1, math.ceil(ttl * 1000)), limit
            )
        )

    def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:
        return self._call("acquire", key, token, ttl, limit)

    def renew(self, key: str, token: str, ttl: float) -> bool:
        return self._call("renew", key, token, ttl)

    def release(self, key: str, token: str) -> bool:
        return self._call("release", key, token, 1)

    def held(self, key: str) -> bool:
        """True while the lease key has an unexpired owner (expired owners are trimmed)."""
        return bool(_LEASE_SCRIPT.run(self.client, 1, self.prefix + key, "held", "-", 1, 1))


class RedisSemaphore(RedisLock):
    """The same atomic lease backend, with capacity supplied by Lease(limit=...)."""


class AsyncRedisLock(RedisLock):
    """`RedisLock` for ``redis.asyncio`` clients: every round trip is awaited, not threaded.

    Same Lua script and keys as `RedisLock`, so sync and async processes contend for one
    lease. Use it from ``async with Lease(...)``; a synchronous ``with`` raises TypeError.
    """

    async def _call(  # type: ignore[override]
        self, op: str, key: str, token: str, ttl: float, limit: int = 1
    ) -> bool:
        _validate_request(key, token, ttl, limit)
        return bool(
            await _LEASE_SCRIPT.arun(
                self.client, 1, self.prefix + key, op, token, max(1, math.ceil(ttl * 1000)), limit
            )
        )

    async def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:  # type: ignore[override]
        return await self._call("acquire", key, token, ttl, limit)

    async def renew(self, key: str, token: str, ttl: float) -> bool:  # type: ignore[override]
        return await self._call("renew", key, token, ttl)

    async def release(self, key: str, token: str) -> bool:  # type: ignore[override]
        return await self._call("release", key, token, 1)

    async def held(self, key: str) -> bool:  # type: ignore[override]
        return bool(await _LEASE_SCRIPT.arun(self.client, 1, self.prefix + key, "held", "-", 1, 1))


class AsyncRedisSemaphore(AsyncRedisLock):
    """`AsyncRedisLock` with capacity supplied by Lease(limit=...)."""


_inherited_sql_resources: list[tuple[Any, dict[str, tuple[str, Any, Any]]]] = []


class _SQLLock:
    dialect: str

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._connections: dict[str, tuple[str, Any, Any]] = {}
        self._lock = _fork.ForkSafeLock()
        self._pid = os.getpid()

    def _process(self) -> None:
        if os.getpid() == self._pid:
            return
        dispose = getattr(self.engine, "dispose", None)
        if dispose is None:
            raise RuntimeError("create SQL lock engines and backends after fork")
        with self._lock:
            if os.getpid() == self._pid:
                return
            # Dropping the last reference can finalize a driver connection from the
            # child and send protocol traffic on the parent's SQL session.
            _inherited_sql_resources.append((getattr(self.engine, "pool", None), self._connections))
            dispose(close=False)
            self._connections = {}
            self._pid = os.getpid()

    def _resource(self, key: str) -> Any:
        if self.dialect == "postgresql":
            return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
        # SQL Server truncates applock resource names to 255 characters. Hashing
        # avoids unrelated long application keys silently sharing one lock.
        return hashlib.sha256(key.encode()).hexdigest()

    def _placeholder(self) -> str:
        dialect = getattr(self.engine, "dialect", None)
        style = getattr(dialect, "paramstyle", "qmark")
        return "%s" if style in {"format", "pyformat"} else "?"

    @staticmethod
    def _discard(conn: Any) -> None:
        # Closing a SQLAlchemy Connection normally returns its session to the pool.
        # On uncertain unlock/acquire outcomes that session must instead be destroyed.
        try:
            invalidate = getattr(conn, "invalidate", None)
            if invalidate is not None:
                invalidate()
        finally:
            conn.close()

    def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:
        self._process()
        _validate_request(key, token, ttl, limit)
        if limit != 1:
            raise ValueError("SQL session locks support capacity one only")
        # A backend owns each connection until its matching key/token releases it.
        # Sessions must never be shared with unrelated application transactions.
        with self._lock:
            if token in self._connections:
                raise RuntimeError("a SQL lease token is already active")
        conn = self.engine.connect()
        try:
            if self.dialect == "postgresql":
                ok = bool(
                    conn.exec_driver_sql(
                        "SELECT pg_try_advisory_lock(%s)", (self._resource(key),)
                    ).scalar()
                )
            else:
                sql = (
                    f"DECLARE @r int; EXEC @r = sp_getapplock @Resource={self._placeholder()}, "
                    "@LockMode='Exclusive', @LockOwner='Session', @LockTimeout=0; SELECT @r"
                )
                ok = int(conn.exec_driver_sql(sql, (self._resource(key),)).scalar()) >= 0
            if ok:
                with self._lock:
                    if token in self._connections:
                        raise RuntimeError("a SQL lease token was acquired concurrently")
                    self._connections[token] = (key, conn, _fork.ForkSafeLock())
                return True
        except BaseException:
            try:
                self._discard(conn)
            except Exception:
                logging.getLogger("python_wrap").exception("SQL lease acquire cleanup failed")
            raise
        conn.close()
        return False

    def renew(self, key: str, token: str, ttl: float) -> bool:
        self._process()
        _validate_request(key, token, ttl, 1)
        with self._lock:
            slot = self._connections.get(token)
        if slot is None or slot[0] != key:
            return False
        _, conn, operation_lock = slot
        with operation_lock:
            with self._lock:
                if self._connections.get(token) is not slot:
                    return False
            if getattr(conn, "invalidated", False) or getattr(conn, "closed", False):
                return False
            try:
                conn.exec_driver_sql("SELECT 1")
                return True
            except Exception:
                return False

    def release(self, key: str, token: str) -> bool:
        self._process()
        with self._lock:
            slot = self._connections.get(token)
            if slot is None or slot[0] != key:
                return False
            del self._connections[token]
        _, conn, operation_lock = slot
        with operation_lock:
            try:
                if getattr(conn, "invalidated", False) or getattr(conn, "closed", False):
                    self._discard(conn)
                    return False
                if self.dialect == "postgresql":
                    released = bool(
                        conn.exec_driver_sql(
                            "SELECT pg_advisory_unlock(%s)", (self._resource(key),)
                        ).scalar()
                    )
                else:
                    sql = (
                        "DECLARE @r int; EXEC @r = sp_releaseapplock "
                        f"@Resource={self._placeholder()}, @LockOwner='Session'; SELECT @r"
                    )
                    released = int(conn.exec_driver_sql(sql, (self._resource(key),)).scalar()) >= 0
            except BaseException:
                try:
                    self._discard(conn)
                except Exception:
                    logging.getLogger("python_wrap").exception("SQL lease release cleanup failed")
                raise
            if released:
                conn.close()
            else:
                self._discard(conn)
            return released


class PgAdvisoryLock(_SQLLock):
    """SQLAlchemy PostgreSQL session advisory locks; TTL is session lifetime.

    Use a dedicated, non-multiplexed connection pool and create engines after fork.
    """

    dialect = "postgresql"


class SqlAppLock(_SQLLock):
    """SQLAlchemy SQL Server session locks (pyodbc/pymssql); TTL is session lifetime.

    Resource names are SHA-256 hashes to avoid the server's 255-character truncation.
    """

    dialect = "mssql"


_LOCAL = LocalLease()


async def _inline(fn: Callable[..., Any], *args: Any) -> Any:
    return fn(*args)


async def _drain(task: asyncio.Task[Any]) -> tuple[Any, BaseException | None, bool]:
    """Settle cleanup even under repeated outside cancellation; remember cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break
    try:
        return task.result(), None, cancelled
    except BaseException as error:
        return None, error, cancelled


class _Renewer:
    """One daemon thread per process renews every active auto-renewing lease.

    A heap of ``(due, seq, lease)`` orders renewals oldest first. ``discard`` marks a lease
    done and leaves its entry in the heap (lazy removal); the heap is rebuilt once most of
    its entries are dead. A renewal that starts after the lease's deadline (its TTL since
    the last successful acquire or renew) marks the lease lost instead of renewing it.
    A fork resets the renewer: the child has no thread and no inherited leases.
    """

    def __init__(self) -> None:
        self._lock = _fork.ForkSafeLock()
        self._heap: list[tuple[float, int, Lease]] = []
        self._callbacks: list[tuple[float, int, Callable[[], None]]] = []
        self._seq = 0
        self._dead = 0
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()

    def _reset_after_fork(self) -> None:
        self._lock = _fork.ForkSafeLock()
        self._heap = []
        self._callbacks = []
        self._seq = self._dead = 0
        self._thread = None
        self._wake = threading.Event()

    def _push(self, lease: Lease, due: float) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (due, self._seq, lease))
        lease._queued = True

    def add(self, lease: Lease) -> None:
        """Schedule renewals for an acquired lease; the first is due at ``ttl / 3``."""
        with self._lock:
            lease._renew_done = False
            self._push(lease, _core.monotonic() + lease.ttl / 3)
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run, daemon=True, name="python-wrap-lease-renewer"
                )
                try:
                    thread.start()
                except BaseException:
                    # The caller releases the lease; its heap entry must not renew it.
                    lease._renew_done = True
                    self._dead += 1
                    raise
                self._thread = thread
            self._wake.set()

    def discard(self, lease: Lease) -> None:
        """Stop renewing ``lease``; its heap entry is dropped when it reaches the top."""
        with self._lock:
            if lease._renew_done:
                return
            lease._renew_done = True
            if lease._queued:
                self._dead += 1
                if self._dead > 32 and self._dead * 2 > len(self._heap):
                    live = [entry for entry in self._heap if not entry[2]._renew_done]
                    for _, _, stale in self._heap:
                        if stale._renew_done:
                            stale._queued = False
                    heapq.heapify(live)
                    self._heap, self._dead = live, 0

    def at(self, deadline: float, callback: Callable[[], None]) -> None:
        """Run a lease cleanup on the existing renewal thread."""
        with self._lock:
            self._seq += 1
            heapq.heappush(self._callbacks, (deadline, self._seq, callback))
            self._wake.set()

    def _next(self) -> tuple[Lease | Callable[[], None] | None, float]:
        """Pop the next due live lease, or return the seconds to wait for one."""
        with self._lock:
            while self._heap or self._callbacks:
                if self._callbacks and (
                    not self._heap or self._callbacks[0][:2] < self._heap[0][:2]
                ):
                    due, _, callback = self._callbacks[0]
                    left = due - _core.monotonic()
                    if left > 0:
                        return None, left
                    heapq.heappop(self._callbacks)
                    return callback, 0.0
                due, _, lease = self._heap[0]
                if lease._renew_done:
                    heapq.heappop(self._heap)
                    lease._queued = False
                    self._dead -= 1
                    continue
                now = _core.monotonic()
                if due > now:
                    return None, due - now
                heapq.heappop(self._heap)
                lease._queued = False
                return lease, 0.0
            return None, 3600.0

    def _run(self) -> None:
        while True:
            self._wake.clear()
            lease, wait = self._next()
            if lease is None:
                self._wake.wait(wait)
                continue
            if not isinstance(lease, Lease):
                try:
                    lease()
                except BaseException:
                    logging.getLogger("python_wrap").exception("lease cleanup failed")
                continue
            # Renewal runs outside the heap lock: a slow store call must not block add/discard.
            try:
                lease._renew()
            except BaseException:
                logging.getLogger("python_wrap").exception("lease renewal failed")
                lease.lost = True
            if lease.lost or lease._renew_done:
                continue
            with self._lock:
                if not lease._renew_done:
                    self._push(lease, _core.monotonic() + lease.ttl / 3)


_RENEWER = _Renewer()
_RENEWER_RESET = _fork.register_reset(_RENEWER._reset_after_fork)


def _poll_delay(attempt: int, ttl: float, left: float | None) -> float:
    """Wait between acquisition attempts: 50 ms doubling to 0.5 s, plus up to 20 % jitter.

    Capped at ``ttl / 3`` and at the time left before the caller's timeout.
    """
    delay: float = min(0.05 * 2 ** min(attempt, 10), 0.5, ttl / 3) * (1 + 0.2 * random.random())
    return delay if left is None else min(delay, left)


class Lease:
    """Single-use sync/async lease context with renewal and bounded acquisition wait.

    Backend operations need client-level I/O timeouts. Cancellation waits for an
    outstanding acquisition/renewal to settle before owner-checked release. The
    caller's exception/cancellation wins over cleanup errors. A lease cannot cross
    a fork and is not a substitute for fencing tokens for strict write exclusion.
    """

    def __init__(
        self,
        key: str,
        *,
        backend: Any = None,
        ttl: float | str = 60,
        limit: int = 1,
        wait: bool = False,
        timeout: float | None = None,
        renew: bool = True,
        on_backend_error: str | None = None,
        _monitor: BackendMonitor | None = None,
    ) -> None:
        """Create a lease. ``on_backend_error`` is ``"raise"`` (the default, also when None:
        a store outage fails the call) or ``"allow"`` (enter without the lease, set
        ``degraded`` and skip renewal and release). It never reads ``configure(backend_errors=)``,
        so ``idempotent`` and ``single_instance`` stay strict unless asked otherwise.
        """
        if on_backend_error not in (None, "raise", "allow"):
            raise ValueError("Lease on_backend_error must be 'raise' or 'allow'")
        self.on_backend_error = on_backend_error or "raise"
        self._monitor = _monitor
        self.degraded = False
        self.key = key
        self.backend: Any = backend if backend is not None else _LOCAL
        self.ttl = seconds(ttl)
        self.token = uuid.uuid4().hex
        _validate_request(key, self.token, self.ttl, limit)
        if timeout is not None:
            timeout = seconds(timeout, positive=False)
        self.limit, self.wait, self.timeout, self.auto_renew = limit, wait, timeout, renew
        self.lost = False
        self._async = _core.is_async(self.backend.acquire)
        self._inline = type(self.backend) is LocalLease  # built-in, in memory: nothing blocks
        # Renewal bookkeeping for the shared _Renewer; the async beat task ignores it.
        self._deadline = math.inf
        self._queued = self._renew_done = False
        self._renew_lock = _fork.ForkSafeLock()
        self._task: asyncio.Task[None] | None = None
        self._lifecycle = _fork.ForkSafeLock()
        self._entering = self._active = self._finished = False
        self._pid = os.getpid()

    def _prepare(self) -> None:
        if os.getpid() != self._pid:
            raise RuntimeError("lease contexts cannot cross a fork")
        with self._lifecycle:
            if self._entering or self._active or self._finished:
                raise RuntimeError(
                    "Lease contexts are single-use and cannot be entered concurrently"
                )
            self._entering = True

    def _try(self) -> bool:
        try:
            started = _core.monotonic()
            acquired = bool(self.backend.acquire(self.key, self.token, self.ttl, self.limit))
            if self._monitor is not None:
                self._monitor.succeeded()
            if acquired:
                self._deadline = started + self.ttl
            return acquired
        except BaseException:
            # An acquire may succeed server-side before its response is lost.
            try:
                self.backend.release(self.key, self.token)
            except Exception:
                logging.getLogger("python_wrap").exception("lease acquire cleanup failed")
            raise

    def _degrade(self, exc: Exception) -> None:
        """Enter without the lease after a store error (``on_backend_error="allow"``)."""
        self.degraded = self._active = True
        if self._monitor is not None:
            self._monitor.failed(exc, "acquire")
            return
        logging.getLogger("python_wrap").warning(
            "lease store failed for %r (%s); entering without the lease",
            self.key,
            type(exc).__name__,
        )
        _core.emit(
            "backend.error",
            self.key,
            backend="lease",
            operation="acquire",
            error=type(exc).__name__,
        )

    def _renew(self) -> None:
        # One renewal at a time per lease; __exit__ takes the same lock after marking the
        # lease done, so no renewal can run after the lease has been released.
        with self._renew_lock:
            if self._renew_done:
                return
            started = _core.monotonic()
            if started > self._deadline:
                self.lost = True  # the store has expired it: renewing now cannot restore it
                return
            try:
                renewed = bool(self.backend.renew(self.key, self.token, self.ttl))
            except Exception:
                renewed = False
            if not renewed:
                self.lost = True
            elif not self.lost:
                self._deadline = started + self.ttl

    async def _try_async(self) -> bool:
        try:
            started = _core.monotonic()
            acquired = bool(await self.backend.acquire(self.key, self.token, self.ttl, self.limit))
            if self._monitor is not None:
                self._monitor.succeeded()
            if acquired:
                self._deadline = started + self.ttl
            return acquired
        except BaseException:
            try:
                await self.backend.release(self.key, self.token)
            except Exception:
                logging.getLogger("python_wrap").exception("lease acquire cleanup failed")
            raise

    async def _renew_async(self) -> None:
        try:
            started = _core.monotonic()
            self.lost = self.lost or started > self._deadline
            if not self.lost:
                self.lost = not await self.backend.renew(self.key, self.token, self.ttl)
                if not self.lost:
                    self._deadline = started + self.ttl
        except Exception:
            self.lost = True

    def _io(self, sync: Callable[..., Any], native: Callable[..., Any], *args: Any) -> Any:
        """Awaitable backend step: native for async backends, inline for local, else threaded."""
        if self._async:
            return native(*args)
        return _inline(sync, *args) if self._inline else asyncio.to_thread(sync, *args)

    def _sync_only(self) -> None:
        if self._async:
            raise TypeError("this lease backend is async; use 'async with', not 'with'")

    def check(self) -> None:
        """Check and extend this active lease, raising LeaseLost if ownership is gone."""
        self._sync_only()
        if os.getpid() != self._pid or not self._active:
            raise RuntimeError("lease is not active in this process")
        self._renew()
        if self.lost:
            raise LeaseLost(self.key)

    async def check_async(self) -> None:
        """Async counterpart of check(); synchronous backend I/O runs in a thread."""
        if self._async:
            if os.getpid() != self._pid or not self._active:
                raise RuntimeError("lease is not active in this process")
            await self._renew_async()
            if self.lost:
                raise LeaseLost(self.key)
            return
        task = asyncio.ensure_future(self._io(self.check, self.check))
        _, error, cancelled = await _drain(task)
        if cancelled:
            raise asyncio.CancelledError
        if error is not None:
            raise error

    def __enter__(self) -> Lease:
        import time

        self._sync_only()
        self._prepare()
        try:
            if self._monitor is not None and self._monitor._skipping():
                self.degraded = self._active = True
                return self
            start = time.monotonic()
            attempt = 0
            try:
                while not self._try():
                    left = (
                        None if self.timeout is None else self.timeout - (time.monotonic() - start)
                    )
                    if not self.wait or (left is not None and left <= 0):
                        raise AlreadyRunning(self.key)
                    time.sleep(_poll_delay(attempt, self.ttl, left))
                    attempt += 1
            except AlreadyRunning:
                raise
            except Exception as exc:
                if self.on_backend_error != "allow":
                    raise
                self._degrade(exc)
                return self
            self._active = True
            if self.auto_renew:
                try:
                    _RENEWER.add(self)
                except BaseException:
                    try:
                        self.backend.release(self.key, self.token)
                    except Exception:
                        logging.getLogger("python_wrap").exception("lease start cleanup failed")
                    self._active, self._finished = False, True
                    raise
            return self
        finally:
            self._entering = False

    def _stop_renewal(self) -> None:
        """Stop scheduling renewals and wait out one that is already running."""
        _RENEWER.discard(self)
        with self._renew_lock:
            pass

    def __exit__(self, typ: Any, exc: Any, tb: Any) -> None:
        if os.getpid() != self._pid:
            if exc is None:
                raise RuntimeError("lease contexts cannot cross a fork")
            return
        if not self._active:
            raise RuntimeError("lease exited without an acquisition")
        if self.degraded:
            self._active, self._finished = False, True
            return
        self._stop_renewal()
        try:
            released = self.backend.release(self.key, self.token)
        except Exception:
            if exc is None:
                raise
            logging.getLogger("python_wrap").exception("lease release failed during error cleanup")
            return
        finally:
            self._active, self._finished = False, True
        if exc is None and (self.lost or not released):
            raise LeaseLost(self.key)

    async def _atry(self) -> bool:
        task = asyncio.ensure_future(self._io(self._try, self._try_async))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            acquired, error, _ = await _drain(task)
            if error is None and acquired:
                release = self.backend.release
                cleanup = asyncio.ensure_future(self._io(release, release, self.key, self.token))
                _, cleanup_error, _ = await _drain(cleanup)
                if cleanup_error is not None:
                    logging.getLogger("python_wrap").warning("cancelled lease cleanup failed")
            raise

    async def __aenter__(self) -> Lease:
        self._prepare()
        try:
            if self._monitor is not None and self._monitor._skipping():
                self.degraded = self._active = True
                return self
            loop = asyncio.get_running_loop()
            start = loop.time()
            attempt = 0
            try:
                while not await self._atry():
                    left = None if self.timeout is None else self.timeout - (loop.time() - start)
                    if not self.wait or (left is not None and left <= 0):
                        raise AlreadyRunning(self.key)
                    await asyncio.sleep(_poll_delay(attempt, self.ttl, left))
                    attempt += 1
            except AlreadyRunning:
                raise
            except Exception as exc:
                if self.on_backend_error != "allow":
                    raise
                self._degrade(exc)
                return self
            self._active = True
            if self.auto_renew:

                async def beat() -> None:
                    while True:
                        await asyncio.sleep(self.ttl / 3)
                        renewal = asyncio.ensure_future(self._io(self._renew, self._renew_async))
                        try:
                            await asyncio.shield(renewal)
                        except asyncio.CancelledError:
                            await _drain(renewal)
                            raise
                        if self.lost:
                            return

                self._task = asyncio.create_task(beat())
            return self
        finally:
            self._entering = False

    async def __aexit__(self, typ: Any, exc: Any, tb: Any) -> None:
        if os.getpid() != self._pid:
            if exc is None:
                raise RuntimeError("lease contexts cannot cross a fork")
            return
        if not self._active:
            raise RuntimeError("lease exited without an acquisition")
        if self.degraded:
            self._active, self._finished = False, True
            return

        async def finish() -> bool:
            if self._task is not None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            release = self.backend.release
            return bool(await self._io(release, release, self.key, self.token))

        cleanup = asyncio.create_task(finish())
        try:
            released, error, cancelled = await _drain(cleanup)
        finally:
            self._active, self._finished = False, True
        if cancelled:
            raise asyncio.CancelledError
        if error is not None:
            if exc is None:
                raise error
            logging.getLogger("python_wrap").warning("lease release failed during error cleanup")
            return
        if exc is None and (self.lost or not released):
            raise LeaseLost(self.key)


def single_instance(
    *,
    key: str | Callable[..., Any] | None = None,
    backend: Any = None,
    ttl: float | str = 60,
    wait: bool = False,
    timeout: float | None = None,
    renew: bool = True,
) -> Callable[[F], F]:
    """Run one call per key under an owner-checked local or distributed lease."""
    ttl = seconds(ttl)

    def decorate(func: F) -> F:
        import functools

        def scope(args: tuple[Any, ...], kw: dict[str, Any]) -> Lease:
            return Lease(
                call_key(func, key, args, kw),
                backend=backend,
                ttl=ttl,
                wait=wait,
                timeout=timeout,
                renew=renew,
            )

        if _core.is_async(func):

            @functools.wraps(func)
            async def aw(*args: Any, **kw: Any) -> Any:
                async with scope(args, kw):
                    return await func(*args, **kw)

            return cast(F, aw)

        @functools.wraps(func)
        def sw(*args: Any, **kw: Any) -> Any:
            with scope(args, kw):
                return func(*args, **kw)

        return cast(F, sw)

    return decorate
