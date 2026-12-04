"""Exercise actual Lua scripts against a disposable Redis, without a Python redis dependency."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from python_wrap import (
    CircuitBreaker,
    CircuitOpenError,
    Quota,
    QuotaExhausted,
    RateLimiter,
    RedisBreakerState,
    RedisLock,
    RedisStore,
    RedisWindow,
    RetryBudget,
    idempotent,
    memoize,
)
from python_wrap._scripts import Script
from python_wrap.coordination import _LEASE_SCRIPT
from python_wrap.llm_shared import _LUA_STEP_SCRIPT, RedisTokenWindow
from python_wrap.quotas import _WINDOW_SCRIPT
from python_wrap.shared import _BUDGET, _BUDGET_SCRIPT, RedisRetryBudget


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

    def mget(self, keys):
        return self.execute("MGET", *keys)

    def set(self, key, value, **kw):
        args = ["SET", key, value]
        for k, v in kw.items():
            args.extend([k.upper()] if v is True else [k.upper(), v])
        return self.execute(*args)

    def delete(self, *keys):
        return self.execute("DEL", *keys)

    def unlink(self, *keys):
        return self.execute("UNLINK", *keys)

    def eval(self, script, count, *args):
        return self.execute("EVAL", script, count, *args)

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


def test_store_roundtrip_ttl_unknown_size_and_escaped_clear(redis_client):
    store = RedisStore(redis_client, "cache[*]?:", on_backend_error="raise")
    other = RedisStore(redis_client, "cacheABC:", on_backend_error="raise")
    store.set(("a",), {"value": 3}, 0.04)
    other.set(("a",), "keep", 60)
    assert store.get(("a",)) == {"value": 3}
    assert store.size() is None
    store.clear()
    assert store.get(("a",)) is None
    assert other.get(("a",)) == "keep"
    store.set("expires", 1, 0.02)
    time.sleep(0.03)
    assert store.get("expires") is None

    @memoize(store=store, ttl=60)
    def cached(value):
        return value * 2

    assert cached(2) == cached(2) == 4
    assert cached.cache_info().currsize is None


def test_redis_lease_atomicity_expiry_and_old_owner_cannot_unlock(redis_client):
    first = RedisLock(redis_client, "leases:")
    second = RedisLock(redis_client, "leases:")
    assert first.acquire("key", "old", 0.03)
    assert not second.acquire("key", "new", 0.03)
    time.sleep(0.04)
    assert second.acquire("key", "new", 1)
    assert not first.release("key", "old")
    assert second.renew("key", "new", 1)
    assert not first.acquire("key", "another", 1)
    assert second.release("key", "new")

    def acquire(index):
        return first.acquire("capacity", str(index), 10, 3)

    with ThreadPoolExecutor(12) as pool:
        assert sum(pool.map(acquire, range(30))) == 3


def test_redis_window_and_quota_are_shared_and_atomic(redis_client):
    a = RedisWindow(redis_client, "window", calls=2, period=0.1)
    b = RedisWindow(redis_client, "window", calls=2, period=0.1)
    assert a.acquire() == b.acquire() == 0
    assert a.acquire() > 0
    a.clear()
    limiter = RateLimiter(backend=a)
    assert limiter.try_acquire() and limiter.try_acquire()
    assert not limiter.try_acquire()
    quota = Quota(5, client=redis_client, key="quota")

    def take(_):
        try:
            return quota.take() >= 0
        except QuotaExhausted:
            return False

    with ThreadPoolExecutor(10) as pool:
        assert sum(pool.map(take, range(20))) == 5
    assert Quota(5, client=redis_client, key="quota").remaining == 0


def test_shared_breaker_rejects_other_instances_and_resets(redis_client):
    state = RedisBreakerState(redis_client)
    a = CircuitBreaker(name="remote", backend=state, failure_threshold=2, recovery_timeout=0.04)
    b = CircuitBreaker(name="remote", backend=state, failure_threshold=2, recovery_timeout=0.04)

    def bad():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        a.call(bad)
    with pytest.raises(ConnectionError):
        b.call(bad)
    with pytest.raises(CircuitOpenError):
        a.call(lambda: 1)
    assert b.state.value == "open"
    time.sleep(0.05)
    assert b.call(lambda: 7) == 7
    assert a.state.value == "closed"
    a.force_open()
    with pytest.raises(CircuitOpenError):
        b.call(lambda: 1)
    a.reset()
    assert b.call(lambda: 1) == 1


def test_redis_idempotency_shared_result_and_lease(redis_client):
    store = RedisStore(redis_client, "idem:", on_backend_error="raise")
    backend = RedisLock(redis_client, "idem-locks:")
    calls = []

    def body():
        calls.append(1)
        return {"done": True}

    a = idempotent(key="same", store=store, backend=backend)(body)
    b = idempotent(key="same", store=store, backend=backend)(body)
    assert a() == b() == {"done": True}
    assert len(calls) == 1


def test_redis_semaphore_release_never_shortens_other_owners_ttl(redis_client):
    backend = RedisLock(redis_client, "unequal-ttl:")
    assert backend.acquire("resource", "long", 1, 2)
    assert backend.acquire("resource", "short", 0.02, 2)
    assert backend.renew("resource", "short", 0.03)
    time.sleep(0.04)
    assert not backend.acquire("resource", "blocked", 1, 1)
    assert backend.release("resource", "long")


def test_redis_reacquire_same_token_is_idempotent(redis_client):
    backend = RedisLock(redis_client, "same-token:")
    assert backend.acquire("resource", "same", 1)
    assert backend.acquire("resource", "same", 1)
    assert not backend.acquire("resource", "other", 1)
    assert backend.release("resource", "same")


def test_redis_half_open_capacity_generation_and_reset_stats(redis_client):
    state = RedisBreakerState(redis_client)
    breaker = CircuitBreaker(
        name="trials",
        backend=state,
        failure_threshold=1,
        recovery_timeout=0.03,
        half_open_max_calls=1,
    )
    breaker.force_open()
    time.sleep(0.04)
    old_generation, trial = breaker._acquire()
    assert trial
    with pytest.raises(CircuitOpenError):
        breaker._acquire()
    # Reset fences out the old trial's late failure.
    breaker.reset()
    breaker._failure(old_generation, trial)
    assert breaker.state.value == "closed"
    assert breaker.stats.failures == 0 and breaker.stats.rejected == 0
    assert breaker.call(lambda: 7) == 7
    assert breaker.stats.successes == 1


def test_redis_failure_window_ignores_old_failures(redis_client):
    backend = RedisBreakerState(redis_client)
    breaker = CircuitBreaker(
        name="windowed", backend=backend, failure_threshold=2, recovery_timeout=1, window=0.03
    )

    def fail():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        breaker.call(fail)
    time.sleep(0.04)
    with pytest.raises(ConnectionError):
        breaker.call(fail)
    assert breaker.state.value == "closed"
    with pytest.raises(ConnectionError):
        breaker.call(fail)
    assert breaker.state.value == "open"


def test_redis_cache_store_infers_shared_idempotency_lock(redis_client):
    calls = []

    def body():
        calls.append(1)
        return 11

    a = idempotent(
        key="auto", store=RedisStore(redis_client, "auto-idem:", on_backend_error="raise")
    )(body)
    b = idempotent(
        key="auto", store=RedisStore(redis_client, "auto-idem:", on_backend_error="raise")
    )(body)
    assert a() == b() == 11 and calls == [1]


def test_redis_semaphore_enforces_capacity(redis_client):
    from python_wrap import RedisSemaphore

    backend = RedisSemaphore(redis_client, "sem-cap:")
    assert backend.acquire("pool", "a", 5, 2)
    assert backend.acquire("pool", "b", 5, 2)
    assert not backend.acquire("pool", "c", 5, 2)
    assert backend.release("pool", "a")
    assert backend.acquire("pool", "c", 5, 2)


def test_redis_checkpoint_and_switch_source_roundtrip(redis_client):
    from python_wrap import RedisCheckpoint, RedisSource

    checkpoint = RedisCheckpoint(redis_client, "ckpt:job")
    assert checkpoint.load() == 0
    checkpoint.save(41)
    assert RedisCheckpoint(redis_client, "ckpt:job").load() == 41

    source = RedisSource(redis_client, "sw:", default=True)
    assert source("feature") is True  # missing key falls back to the default
    redis_client.set("sw:feature", "off")
    assert source("feature") is False
    redis_client.set("sw:feature", "on")
    assert source("feature") is True


class AsyncClient:
    """Awaitable ``eval`` over the sync test client, as ``redis.asyncio`` exposes it."""

    def __init__(self, sync):
        self.sync = sync

    async def eval(self, *args):
        return self.sync.eval(*args)


def test_async_and_sync_processes_share_breaker_and_lease_state(redis_client):
    import asyncio

    from python_wrap import Lease
    from python_wrap.coordination import AlreadyRunning, AsyncRedisLock
    from python_wrap.shared import AsyncRedisBreakerState

    sync_breaker = CircuitBreaker(
        name="mixed", failure_threshold=1, backend=RedisBreakerState(redis_client, state_ttl=0)
    )
    async_breaker = CircuitBreaker(
        name="mixed",
        failure_threshold=1,
        backend=AsyncRedisBreakerState(AsyncClient(redis_client)),
    )
    sync_breaker.reset()

    @async_breaker
    async def boom():
        raise ValueError

    with pytest.raises(ValueError):
        asyncio.run(boom())
    with pytest.raises(CircuitOpenError):
        sync_breaker.call(lambda: None)

    async def contend():
        async with Lease("mixed-job", backend=AsyncRedisLock(AsyncClient(redis_client)), ttl=5):
            with pytest.raises(AlreadyRunning), Lease("mixed-job", backend=RedisLock(redis_client)):
                pass

    asyncio.run(contend())


def test_breaker_state_uses_evalsha_and_reloads_on_noscript(redis_client):
    class ShaClient(Client):
        def evalsha(self, sha, count, *args):
            return self.execute("EVALSHA", sha, count, *args)

    client = ShaClient(redis_client.path)
    client.execute("SCRIPT", "FLUSH")
    breaker = CircuitBreaker(name="sha", backend=RedisBreakerState(client, state_ttl=0))
    assert breaker.call(lambda: 1) == 1  # NOSCRIPT, then EVAL loads it
    assert breaker.call(lambda: 2) == 2  # EVALSHA hits


def test_redis_failure_rate_needs_volume_and_share(redis_client):
    def run(breaker, failures, successes):
        for ok in [True] * successes + [False] * failures:
            with contextlib.suppress(ConnectionError):
                breaker.call((lambda: 1) if ok else _raise)

    def _raise():
        raise ConnectionError

    options = {"failure_rate": 0.5, "minimum_calls": 20, "window": 10}
    quiet = CircuitBreaker(
        name="rate-quiet", backend=RedisBreakerState(redis_client, state_ttl=0), **options
    )
    quiet.reset()
    run(quiet, 5, 95)
    assert quiet.state.value == "closed"
    assert quiet.stats.failure_rate == pytest.approx(0.05)
    busy = CircuitBreaker(name="rate-busy", backend=RedisBreakerState(redis_client), **options)
    busy.reset()
    run(busy, 15, 5)
    assert busy.state.value == "open"


def test_redis_tags_and_stampede_lease_across_wrappers(redis_client):
    from python_wrap import invalidate_tags
    from python_wrap.caching import _tag_keys

    store = RedisStore(redis_client, "tagged:", on_backend_error="raise")
    calls = []

    def price(sku):
        calls.append(sku)
        time.sleep(0.05)
        return len(calls)

    lock = RedisLock(redis_client, "memo-locks:")
    workers = [
        memoize(store=store, ttl=60, lock=lock, lock_wait=0.01, tags=lambda sku: [f"sku:{sku}"])(
            price
        )
        for _ in range(8)
    ]
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(lambda fn: fn("a1"), workers)) == {1}
    assert calls == ["a1"]
    assert invalidate_tags("sku:a1", client=redis_client, require_shared=True) == 1
    redis_client.delete(*_tag_keys(["sku:a1"]))
    assert workers[3]("a1") == 2


def test_redis_http_pause_is_visible_immediately_and_cannot_shorten(redis_client):
    from types import SimpleNamespace

    from python_wrap.errors import RateLimitExceeded
    from python_wrap.http import _EXTEND_PAUSE, HttpPolicy, HttpRetryPolicy

    class PauseClient(ShaClient):
        def pttl(self, key):
            return self.execute("PTTL", key)

    host = "pause.example"
    retry = HttpRetryPolicy(max_retry_after=5)
    first, second, peer = [
        HttpPolicy(shared=PauseClient(redis_client.path), retry=retry) for _ in range(3)
    ]

    def request_while_first_sets_pause():
        first.call(host, lambda: SimpleNamespace(status_code=429, headers={"Retry-After": "30"}))
        return SimpleNamespace(status_code=429, headers={"Retry-After": "1"})

    def send():
        return SimpleNamespace(status_code=200, headers={})

    assert peer.call(host, send).status_code == 200
    assert second.call(host, request_while_first_sets_pause).status_code == 429
    assert peer.shared.loaded(Script(_EXTEND_PAUSE))
    with pytest.raises(RateLimitExceeded) as rejected:
        peer.call(host, lambda: pytest.fail("the shared pause should prevent this request"))
    assert rejected.value.retry_after > 5
    assert peer.call("other.example", send).status_code == 200


def test_redis_half_open_rejection_has_positive_wait(redis_client):
    """A caller rejected while the single trial slot is in use must not get a zero wait."""
    breaker = CircuitBreaker(
        name="g10-half-open",
        failure_threshold=1,
        recovery_timeout=0.2,
        half_open_max_calls=1,
        backend=RedisBreakerState(redis_client, state_ttl=0),
    )

    def boom() -> None:
        raise ConnectionError("boom")

    with pytest.raises(ConnectionError):
        breaker.call(boom)  # opens the breaker
    time.sleep(0.3)  # recovery elapsed: the next admission is the half-open trial
    generation, trial = breaker._acquire()
    assert trial is True
    with pytest.raises(CircuitOpenError) as rejected:
        breaker._acquire()  # the only trial slot is in use
    assert rejected.value.retry_after > 0
    breaker._release(generation, trial)


def test_open_breaker_rejects_locally_with_few_store_commands(redis_client):
    class Recording:
        """Forwards to the live client and counts every command sent to the store."""

        def __init__(self, inner):
            self.inner, self.commands = inner, 0

        def eval(self, script, count, *args):
            self.commands += 1
            return self.inner.eval(script, count, *args)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    rec = Recording(redis_client)
    state = RedisBreakerState(rec, "cached-open:", state_ttl=1)
    breaker = CircuitBreaker(
        name="cached-open-name", failure_threshold=1, recovery_timeout=30, backend=state
    )

    def boom():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        breaker.call(boom)
    with pytest.raises(CircuitOpenError):
        breaker.call(lambda: "never")  # the store answers once and the open state is cached
    before = rec.commands
    for _ in range(1000):
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: "never")
    assert rec.commands - before < 10


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class ShaClient(Client):
    """`Client` with ``EVALSHA``, so the library takes the hash path first."""

    def evalsha(self, sha, count, *args):
        return self.execute("EVALSHA", sha, count, *args)

    def loaded(self, script: Script) -> bool:
        return self.execute("SCRIPT", "EXISTS", script.sha) == [1]


def test_budget_script_deposit_withdraw_totals(redis_client):
    backend = RedisRetryBudget(redis_client, _name("budget-live"))
    budget = RetryBudget(ratio=0.5, min_per_second=0, window=10, backend=backend)
    for _ in range(4):
        budget.deposit()
    assert backend.totals(budget) == (4, 0)  # totals flushes the batched deposits
    assert [budget.try_withdraw() for _ in range(3)] == [True, True, False]
    assert backend.totals(budget) == (4, 2)
    assert budget.stats.requests == 4 and budget.stats.retries == 2


def test_budget_deposit_count_argument_defaults_to_one(redis_client):
    backend = RedisRetryBudget(redis_client, _name("budget-count"))
    width, ratio, reserve = 1000, 0.2, 0
    # An old caller sends four arguments and counts one; a new one sends a count.
    assert redis_client.eval(_BUDGET, 1, backend.key, "deposit", width, ratio, reserve) == 1
    assert redis_client.eval(_BUDGET, 1, backend.key, "deposit", width, ratio, reserve, 3) == 1
    assert redis_client.eval(_BUDGET, 1, backend.key, "totals", width, ratio, reserve) == [4, 0]


def test_budget_slots_expire(redis_client):
    backend = RedisRetryBudget(redis_client, _name("budget-expire"))
    budget = RetryBudget(ratio=0.5, min_per_second=0, window=0.3, backend=backend)
    budget.deposit()
    assert backend.totals(budget) == (1, 0)
    time.sleep(0.6)  # the hash expires twelve slots after its last write
    assert backend.totals(budget) == (0, 0)


def test_budget_shared_between_two_clients(redis_client):
    name = _name("budget-share")
    first = RedisRetryBudget(Client(redis_client.path), name)
    second = RedisRetryBudget(Client(redis_client.path), name)
    # ratio 0 and a reserve of 0.2 * 10 = 2 retries: both budgets draw on one reserve.
    a = RetryBudget(ratio=0, min_per_second=0.2, window=10, backend=first)
    b = RetryBudget(ratio=0, min_per_second=0.2, window=10, backend=second)
    assert a.try_withdraw() and b.try_withdraw()
    assert not a.try_withdraw()
    assert b.stats.retries == 2 and a.stats.rejected == 1


def test_scripts_reload_on_noscript(redis_client):
    client = ShaClient(redis_client.path)
    client.execute("SCRIPT", "FLUSH")
    # Each script runs once, the server forgets it, and the next call must reload it.
    window = RedisWindow(client, _name("reload-window"), calls=2, period=1)
    assert window.acquire() == 0
    assert client.loaded(_WINDOW_SCRIPT)
    client.execute("SCRIPT", "FLUSH")
    assert window.acquire() == 0 and client.loaded(_WINDOW_SCRIPT)

    lock = RedisLock(client, _name("reload-lease") + ":")
    assert lock.acquire("key", "t1", 5)
    client.execute("SCRIPT", "FLUSH")
    assert lock.renew("key", "t1", 5) and client.loaded(_LEASE_SCRIPT)

    backend = RedisRetryBudget(client, _name("reload-budget"), flush_every=1)
    budget = RetryBudget(ratio=0.5, min_per_second=0, window=10, backend=backend)
    budget.deposit()
    client.execute("SCRIPT", "FLUSH")
    budget.deposit()  # the deposit reloads the script and counts both requests
    assert backend.totals(budget) == (2, 0) and client.loaded(_BUDGET_SCRIPT)

    tokens = RedisTokenWindow(client, _name("reload-tokens"), prefix="python-wrap:tokens")
    assert tokens.reserve(1, 10, 1) == 0
    client.execute("SCRIPT", "FLUSH")
    assert tokens.reserve(1, 10, 1) == 0 and client.loaded(_LUA_STEP_SCRIPT)


def _limit_worker(path, active, peak, rounds):
    from python_wrap import Bulkhead, RedisSemaphore

    backend = RedisSemaphore(Client(path), "two-proc:")
    bulkhead = Bulkhead(
        2,
        name="pool",
        backend=backend,
        timeout=30,
        ttl=5,
        slot_idle=0.03,
        on_backend_error="raise",
    )

    def one(_):
        with bulkhead:
            with active.get_lock():
                active.value += 1
                peak.value = max(peak.value, active.value)
            time.sleep(0.02)
            with active.get_lock():
                active.value -= 1

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, range(rounds)))


def test_bulkhead_limit_holds_across_two_processes(redis_client):
    import multiprocessing

    ctx = multiprocessing.get_context("fork")
    active, peak = ctx.Value("i", 0), ctx.Value("i", 0)
    workers = [
        ctx.Process(target=_limit_worker, args=(redis_client.path, active, peak, 8))
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(90)
    assert [worker.exitcode for worker in workers] == [0, 0]
    assert active.value == 0
    assert peak.value <= 2  # the shared capacity holds across both processes


def test_async_retry_budget_shares_allowance_on_live_redis(redis_client):
    import asyncio

    from python_wrap import retry
    from python_wrap.shared import AsyncRedisRetryBudget, SharedBackends

    name = _name("async-budget")
    backend = SharedBackends(client=AsyncClient(redis_client)).budget_backend(name)
    assert isinstance(backend, AsyncRedisRetryBudget)
    budget = RetryBudget(ratio=0, min_per_second=0.1, window=10, backend=backend)
    peer = RetryBudget(
        ratio=0, min_per_second=0.1, window=10, backend=RedisRetryBudget(redis_client, name)
    )
    attempts = []

    @retry(max_attempts=3, delay=0, budget=budget)
    async def fail():
        attempts.append(1)
        raise ConnectionError

    async def check():
        with pytest.raises(ConnectionError):
            await fail()
        snapshot = await budget.astats()
        assert (snapshot.requests, snapshot.retries, snapshot.rejected, snapshot.allowed) == (
            1,
            1,
            1,
            0,
        )

    asyncio.run(check())
    assert len(attempts) == 2
    assert not peer.try_withdraw()
