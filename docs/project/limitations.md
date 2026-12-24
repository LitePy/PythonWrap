# Known limitations

python-wrap tries to do the obvious thing, and where it cannot, to say so. These are the places where a decorator does less than you might assume, and what to do instead.

## `timeout`

**The thread fallback cannot stop the work.** How a sync function is interrupted depends on where it runs:

| Where | Mechanism | Stops the function? |
| --- | --- | --- |
| `async def` | `asyncio.wait_for` | Yes (the coroutine is cancelled) |
| Unix, main thread | `SIGALRM` timer | Yes (the call is interrupted) |
| Windows, non-main thread, or `use_signals=False` | Daemon worker thread; the caller stops waiting | **No** |

With the thread fallback the caller gets `TimeoutExpired` at the deadline, but the function keeps running in the background until it returns on its own, and its result is discarded. Side effects (writes, requests) still happen. If you need real cancellation, make the function cooperative (call `checkpoint()` or poll `cancel_requested()`, see [Cooperative cancellation](../features/resilience/timeout.md#cooperative-cancellation); or check a flag, use the library's own timeout parameter such as `requests.get(timeout=...)`), or use `async def`.

**Windows.** There is no `SIGALRM` on Windows, so *every* synchronous `timeout`, including one on the main thread, uses the thread fallback. Treat the table above as the whole story there: the deadline releases the caller, never the work. The same applies on Unix to any call from a non-main thread, which is the path covered by the test suite (the caller is released at the deadline, the worker keeps running to completion and still sees the caller's `contextvars`). The Windows path itself has not been exercised by our test runs.

What that means in practice:

- The function runs on a pooled `timeout-worker-N` thread, not on the caller's thread. Code that relies on thread-local state, thread-affine handles (some GUI, COM or database connections) or `threading.current_thread()` behaves differently.
- An abandoned worker keeps its locks, connections and memory until the call returns. Repeated timeouts of a call that never returns accumulate stuck daemon threads; there is no cap on them.
- Abandoned workers are daemon threads, so they are killed abruptly at interpreter exit, possibly mid-write.
- `with timeout(...)` blocks are not available (they raise `RuntimeError`), because a block cannot be moved to another thread.

Related details:

- Signal-based timeouts need the **main thread**. `use_signals=True` raises `RuntimeError` anywhere else.
- A C call that does not release the interpreter (a long regex, a blocking C extension) is interrupted only when control returns to Python.
- `TimeoutExpired` is an ordinary exception. A `retry` with the default `on=Exception` that wraps the function inside an outer `timeout` can catch it. See [Stacking](../get-started/stacking.md#timeout-above-or-below-retry).

## Shared state on methods

`rate_limit`, `throttle` and `debounce` keep their state on the **decorated function**, not on the instance. When you decorate a method, every instance shares one limiter, one throttle window and one pending debounced call by default. **Addressed with an opt-in:** `per_instance=True` and `key=` split the state (see below and [Per key and per instance](../features/concurrency/throttle-debounce.md#per-key-and-per-instance)). Defaults are unchanged, so existing code keeps the shared behavior until you opt in.

```python
from python_wrap import throttle

class Sensor:
    def __init__(self, name: str) -> None:
        self.name = name

    @throttle(60)
    def read(self) -> str:
        return self.name

a, b = Sensor("a"), Sensor("b")
assert a.read() == "a"
assert b.read() == "a"   # skipped: shares the window with `a`, returns its result
```

What to do:

- Pass `per_instance=True` to `rate_limit`, `throttle` or `debounce` to give each instance its own limiter, window or pending call. Instances are held through a weak reference, so they stay collectable (they must be weak-referenceable).
- `rate_limit`, `throttle`, `debounce` and `singleflight` accept `key=` to split the state by any value, for example `key=lambda self, *a, **kw: self.tenant`.
- `debounce` with `key=` or `per_instance=`: `.cancel()` and `.flush()` take a call's arguments to pick the slot, for example `Doc.save.flush(doc)`.

## `memoize` on methods

`self` is part of the cache key, so results are per instance, but a plain `@memoize` method holds a **strong reference** to every instance it has seen, so instances are never garbage collected while their entries are cached. **Addressed with an opt-in:** `per_instance=True` (below); the default is unchanged, and `python -m python_wrap doctor` flags the unbounded plain case as PW011.

Mitigations:

- Use `per_instance=True`: each instance gets its own cache through a weak reference, so instances stay collectable (they must be weak-referenceable). See [Per-instance method caches](../features/caching/memoize.md#per-instance-method-caches).
- Set `maxsize` and/or `ttl` so entries (and the instances they pin) are eventually dropped.
- Use `key=` that ignores `self` (for results that do not depend on the instance), so the instance is not stored.
- Call `cache_clear()` when a long-lived cache has served its purpose.

Also note that for sync functions two threads that miss on the same key at the same moment may both compute the value (the function is never called while holding the lock); the last stored result wins. Pass `singleflight=True` to `memoize` if the computation must not run twice ([details](../features/caching/memoize.md#one-computation-per-key-across-threads)).

## `measure_memory` and `profile`

- **`measure_memory`** uses `tracemalloc`, which is process-global. Measured calls are therefore **serialised**: a measured call that starts while another one runs in a different thread or task waits for it (coroutines wait with `await`, without blocking the loop), so two measurements never share the peak counter. Allocations made by *unmeasured* threads or tasks during a call are still counted. Nested measured calls (and tasks or `asyncio.to_thread` workers started inside one) join the outer measurement instead of waiting. `exclusive=False` turns serialisation off. Only memory allocated through Python's allocator is seen (C extensions that bypass it are invisible), and tracing slows the program.
- **`profile`** on an `async def` function switches the profiler on only while that coroutine runs and off at every `await`, so work the event loop does for other tasks is not included. cProfile allows one active profiler per thread (per process on Python 3.12+): overlapping profiled calls, including concurrent tasks of one profiled coroutine function, run unprofiled with a warning logged once. Work handed to threads or to tasks the function creates is not profiled.

## `revert_on_failure`

It restores attribute values from a copy. In-place mutation of a container (`self.items.append(x)`) is undone, but the attribute ends up pointing at a **new** object, so other references to the old container still see the mutation. A shallow copy does not protect nested objects; use `deep=True`. Values that cannot be copied are restored by reference. It undoes attribute changes only, not external side effects, and `__slots__` classes need `attrs=`.

## `transactional`

If your function has a `tx` parameter, it is passed as the keyword `tx=`. Put `tx` **last or keyword-only** so callers cannot supply it positionally by accident. A rollback callback that raises is logged, and the remaining callbacks still run; a commit callback that raises propagates and skips the remaining commit callbacks.

## Pickling and process pools

Decorated functions pickle by reference, so the rules are those of plain functions: the function must be reachable by its module and qualified name. Functions defined inside another function, lambdas, and functions defined in `__main__` of an interactive session cannot be sent to a `"spawn"` worker.

With default backends, each worker has its own cache, rate limiter, circuit breaker,
bulkhead and counters. A pool-wide limit requires an explicitly shared backend; `python -m python_wrap doctor --multiprocess` (PW012) lists the layers that lack one. Forked
workers also need the [documented child-reset lifecycle](migration-0.3.md#forked-workers) for in-process state. Policy watches and SQL lock backends restart on their own in a forked child. `CircuitBreaker`, `RateLimiter`, `Bulkhead`, `RetryBudget`, `Transaction`, `Policy` and `testing.FakeClock` raise `TypeError` when pickled or copied. A `cached_property` value is not pickled with its instance and is computed again after unpickling. See [Process pools and pickling](../get-started/async-and-methods.md#process-pools-and-pickling).

## Optional distributed coordination

Default state remains local to each worker. Redis backends are explicit and all workers
must use matching names, prefixes and configuration. Backend connection timeouts remain
the application's responsibility. A lost/expired lease cannot cancel an external write,
and idempotency result storage cannot close the crash gap between an external effect
and recording its result. For external effects such as HTTP calls or emails, use downstream
fencing, database uniqueness or transactions when that gap matters. For work whose effect
is a write to the application's own database, `idempotent(store=SqlResultStore(engine), connection=...)`
records the key in the same transaction, which closes that gap.
[Coordination details](../features/concurrency/leases-and-idempotency.md).

`max_waiting` on a shared bulkhead is per process; the backend enforces global active
capacity. Shared bulkhead `active`/`waiting` statistics are local. External cache counts
can be unknown (`CacheInfo.currsize is None`), and synchronous Redis cache operations
block an async `memoize` wrapper (**addressed with opt-ins**): use `amemoize` with `AsyncRedisStore` or
`ThreadedStore(RedisStore(...))`, and `AsyncRedisWindow` for async rate limits. An explicit health registry is a structural snapshot, not
proof that a remote service will accept the next request.

Buffered submissions are in-memory by default. **Addressed with an opt-in:** a writer with a `journal=`
(`SQLiteJournal`, `RedisStreamJournal`) gives at-least-once delivery with replay
after a restart. Shutdown has a bounded drain, failed writes are counted, and pending
parent records are discarded in forked children (a child never replays a journal on its
own). A journal is not a broker: one journal serves one live writer.

## Other things to know

- **`debounce`** (sync) runs the function on a daemon timer thread, so it may be abandoned at interpreter exit with a call still pending. Call `.flush()` before shutting down if the last call matters.
- **`enforce_types`** accepts, rather than rejects, annotations it cannot check (non-runtime-checkable protocols, unresolved forward references, `ClassVar`, `Self`). **Addressed with an opt-in:** `strict=True` raises `UnsupportedAnnotationError` for them. `TypedDict` is now checked by default (a [behaviour change](migration-0.3.md#stricter-enforce_types)). It adds per-call cost proportional to container size. See [Validation](../features/correctness/validation.md#supported-annotations).
- **`retry`** with `max_attempts=None` retries forever. Pair it with `max_delay` and an `on=` that names only transient errors.
- **Signal timers are process-wide.** `timeout` restores the previous `SIGALRM` handler and any armed timer afterwards, but other code that installs its own `SIGALRM` handler concurrently can conflict. `timeout` emits `SignalTimerConflictWarning` when it finds one and `doctor` reports PW010; see [SIGALRM conflicts](../features/resilience/timeout.md#sigalrm-conflicts).

## `asyncio`, `anyio` and `trio`

The async primitives (`timeout`, `Bulkhead`, `hedge`, `gather_limit`, `periodic`, `race`, the async retry loop and the rest) are built on **`asyncio`**. That covers:

- plain `asyncio` programs;
- **`anyio` running on its `asyncio` backend**, which is what FastAPI and Starlette use;
- FastAPI, Starlette and any other ASGI server running on an `asyncio` loop.

**`trio` is not supported.** The decorators call `asyncio` APIs (`asyncio.wait_for`, `asyncio.create_task`, `asyncio.Lock`) directly, so under a `trio` run they fail with a "no running event loop" `RuntimeError`, and `anyio` on its `trio` backend inherits that. Cancellation handling also assumes `asyncio.CancelledError`. Sync decorators, which do not touch an event loop, work wherever you run them. If you need `trio`, wrap calls in its own primitives (`trio.fail_after`) and use python-wrap only for the sync layers.
