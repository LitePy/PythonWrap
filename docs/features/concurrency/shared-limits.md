# Shared limits, quotas, and circuit state

Default limiters, breakers and bulkheads are in-process. Optional Redis backends extend
coordination across workers; they take a client created by your application.

When a shared store is down, breakers, rate windows, quotas, bulkheads and retry budgets
raise by default (`on_backend_error="raise"`). Caches allow, and token windows fall back to
a local bucket; see [store-down rules](#when-the-shared-store-is-down). Release 0.5.0 changes
the default for these backends to `"local"`; set `configure(backend_errors="raise")` to keep
today's behaviour after upgrading.

## A run quota

```python
from python_wrap import Quota, QuotaExhausted

quota = Quota(2, name="import")
assert quota.take() == 1
assert quota.take() == 0
try:
    quota.take()
except QuotaExhausted:
    pass
else:
    raise AssertionError("quota should be exhausted")
```

`.take(amount)` is atomic; `.remaining` reports allowance and `.reset()` explicitly
starts over. To share a quota use `client=`, a unique Redis `key=` for the run, and an
optional `ttl=` for retention. A per-run quota is different from a rolling rate limit.

## Redis sliding windows

<!-- skip -->
```python
from python_wrap import RateLimiter, RedisWindow

window = RedisWindow(client, key="myapp:vendor-window", calls=30, period=60)
limiter = RateLimiter(backend=window, name="vendor", block=True)

@limiter
def fetch_trials():
    return request_trials()
```

The admission decision is one atomic Lua operation using Redis's clock. Calls in every
process with the same namespace and configuration share the limit. `shared_rate_limit`
is a lighter decorator around a `RedisWindow`. Async wrappers offload backend calls;
set finite Redis I/O timeouts. Backend errors propagate rather than treating an unknown
admission decision as success. `reset()`/`clear()` is an administrative/test operation.

`RedisWindow` takes a synchronous client, so async callers spend a worker thread on every
round trip. With a `redis.asyncio` client use `AsyncRedisWindow` instead: same Lua
script, keys and semantics (sync and async processes can share one window), but
`acquire()` is awaited on the event loop. It works with `shared_rate_limit` and
`RateLimiter(backend=...)` on `async def` functions only; decorating a synchronous
function with it raises `TypeError`.

<!-- skip -->
```python
import redis.asyncio as aioredis

from python_wrap import AsyncRedisWindow, RateLimiter, shared_rate_limit

window = AsyncRedisWindow(aioredis.Redis(), key="myapp:vendor-window", calls=30, period=60)

@shared_rate_limit(window, block=True)
async def fetch_trials():
    return await request_trials()

limiter = RateLimiter(backend=window, name="vendor")  # async def code only
```

## Shared circuit breakers

<!-- skip -->
```python
from python_wrap import CircuitBreaker, RedisBreakerState

breaker = CircuitBreaker(name="catalog", failure_threshold=5, window=60,
                         recovery_timeout=30, half_open_max_calls=1,
                         on=(ConnectionError, TimeoutError),
                         backend=RedisBreakerState(client))

@breaker
def fetch_catalog():
    return request_catalog()
```

All participants must use the same name and configuration. `window=` counts failures
within a time window; without it the existing consecutive-failure policy remains.
`on=` and `exclude=` keep validation or other non-transient errors from tripping the
breaker. Open circuits raise `CircuitOpenError`, which retry never retries in 0.3.

Redis tracks state, failure counts and half-open reservations atomically. Trial
reservations have bounded lifetimes so a crashed probing worker cannot hold a slot
forever. Late results from an older breaker generation are ignored. `.force_open()`
and `.reset()` support maintenance and tests. See [circuit breaker](../resilience/circuit-breaker.md).

A closed state read from Redis is trusted for `state_ttl` seconds (default 1.0). Calls
are then admitted without a round trip, and successes are counted locally and sent in
one batch every `flush_interval` seconds or `flush_every` calls. Failures, half-open
trials, `reset()` and `force_open()` always go to Redis; a failure first sends the
batched successes, so consecutive-failure counting stays exact. The trade: after one
process opens the breaker, another may admit calls for up to `state_ttl`. Use
`RedisBreakerState(client, state_ttl=0)` for one round trip per call.

## Shared bulkheads

<!-- skip -->
```python
from python_wrap import Bulkhead, RedisSemaphore

capacity = Bulkhead(5, name="myapp:openai", backend=RedisSemaphore(client),
                    ttl=60, max_waiting=20, timeout=2)

@capacity
async def call_model():
    return await request_model()
```

The lease-backed capacity is shared; `max_waiting` bounds the queue in **each process**.
`active` and `waiting` report local calls, not a global monitor. Sync and async context
managers work too. For shared async use `async with capacity` so release can await
backend I/O. A release error is logged through `backend.error` with `operation="release"`
and does not fail the call: the call's result or exception is kept, and the slot expires
at its `ttl`. Lease expiry has the same [limits](leases-and-idempotency.md#redis-and-sql-backends)
as a distributed lock; long external work must tolerate a lost lease.

Shared capacity costs two store round trips per call (acquire and release) and no thread
per call. Each process runs one renewal thread for all of its leases, started on the first
shared acquire; a slow store call in that thread delays other renewals in the same process,
so keep the client's socket timeout short. A process that restarts or forks starts with no
renewal thread and renews only leases it acquired itself. Waiting callers back off their
polls from 50 ms up to 0.5 s (capped at `ttl / 3` and the time left), with up to 20 % jitter.

## Async services

`AsyncRedisBreakerState` and `AsyncRedisSemaphore` are the `redis.asyncio` counterparts of
`RedisBreakerState` and `RedisSemaphore`. They use the same script and keys, so sync and
async processes share one breaker or capacity pool. A breaker with an async backend
protects `async def` functions only; calling a sync function through it raises `TypeError`.
Its `.state` and `.stats` report the last state the store returned in this process. Use
`await breaker.areset()` and `await breaker.aforce_open()`, because `reset()` and
`force_open()` raise `TypeError`. `AsyncRedisSemaphore` works with `SharedBulkhead` and
`Bulkhead(..., backend=...)`; sync `acquire()` raises `TypeError`. Passing an async client
to `SharedBackends(client=...)`, or `shared=` on a preset or policy, selects these async
backends, including `AsyncRedisRetryBudget` for shared retry budgets. Use
`await budget.astats()` to inspect an async budget.

<!-- skip -->
```python
import redis.asyncio as aioredis

from python_wrap import CircuitBreaker
from python_wrap.shared import AsyncRedisBreakerState

breaker = CircuitBreaker(name="vendor", backend=AsyncRedisBreakerState(aioredis.Redis()))

@breaker
async def fetch_quote(sku: str) -> dict:
    return await request_quote(sku)
```

## When the shared store is down

Every shared backend takes the same option, `on_backend_error`:

| Value | Effect |
|---|---|
| `"raise"` (0.4.x default) | The store error propagates. |
| `"local"` | Use this process's own breaker, window, quota or bulkhead cap until the store answers. |
| `"allow"` | Admit the call and skip accounting. |

The shared backend default changes from `"raise"` to `"local"` in 0.5.0. Set the mode
explicitly on the backend or in `configure(backend_errors=...)` to pin it across releases.

Caches take `on_backend_error` too: `"allow"` (a miss, writes dropped) is their default, and
`"local"` behaves like `"allow"`. Token windows default to `"local"`. Leases
(`Lease(..., on_backend_error="allow")`) enter without the lease and set `degraded`; memoize
uses that to compute the value when its lock store is down. Cache decorators back off lease
requests for one second after an acquisition error and report when Redis answers again.
`Lease` itself defaults to
`"raise"`, which `idempotent` and `single_instance` keep.

<!-- skip -->
```python
from python_wrap import CircuitBreaker, configure
from python_wrap.shared import RedisBreakerState

configure(backend_errors="local")  # project default for every shared backend
breaker = CircuitBreaker(name="vendor", backend=RedisBreakerState(client),
                         retry_backend_after=1.0)  # skip a dead store for 1 s
```

The first error logs a WARNING and emits `backend.error` (fields `backend`, `operation`, `error`); the next
success emits `backend.recovered`. Repeated failures while the store stays down log one
WARNING per interval, not one per call. While a fallback is active `health.summary()` reports
`degraded`. Idempotency result stores always raise. `RedisStore` and `AsyncRedisStore` keep
`fail_open` as a deprecated alias (removed in 0.6.0; `True` is `"allow"`, `False` is `"raise"`);
`RedisSource` takes `on_backend_error` and answers its `default`.

See [quotas API](../../api/quotas.md), [shared backends API](../../api/shared.md),
and [bulkhead API](../../api/bulkhead.md).
