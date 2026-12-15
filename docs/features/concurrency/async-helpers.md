# Async helpers

Small helpers for the things every asyncio project ends up hand-writing: bounded `gather`, bounded `map`, racing, and calling async code from sync code. They live in `python_wrap.aio`.

```python
import asyncio
from python_wrap.aio import gather_limit

async def download(n: int) -> str:
    await asyncio.sleep(0)
    return f"file-{n}"

async def main() -> None:
    files = await gather_limit(*(download(n) for n in range(20)), limit=5)
    assert files[0] == "file-0"

asyncio.run(main())
```

## When to use it

| Helper | One-line behaviour |
| --- | --- |
| [`gather_limit`](#gather_limit) | `asyncio.gather`, but at most `limit` run at once. |
| [`gather_settled`](#gather_settled) | Partial-failure bounded fan-out with optional overall `timeout`, returning a `SettledResult`. |
| [`map_async`](#map_async-and-amap_iter) | Apply an async function to every item, `limit` at a time; get a list. |
| [`amap_iter`](#map_async-and-amap_iter) | Same, as an async generator: results stream out. |
| [`race`](#race) | First success wins; the others are cancelled. |
| [`run_sync`](#run_sync) | Run a coroutine from sync code (never inside a running loop). |
| [`iter_timeout` / `retry_iter`](#streaming-iter_timeout-and-retry_iter) | Sync/async generator timeouts (`first_item`, `item_gap`, `total`) and duplicate-safe retries. |

To cap calls to one function or resource across your whole program, use a [Bulkhead](bulkheads.md) instead.

!!! note "No task is left behind"
    Every helper owns the tasks it starts. When it returns, raises, is cancelled or (for `amap_iter`) is closed early, all of them have been cancelled *and awaited*. Nothing keeps running in the background, and you never see "Task exception was never retrieved" or "coroutine was never awaited" warnings from them.

## gather_limit

Like `asyncio.gather`, but coroutines are started only when one of the `limit` slots is free. Results come back in input order.

```python
import asyncio
from python_wrap.aio import gather_limit

running = 0
peak = 0

async def download(n: int) -> str:
    global running, peak
    running += 1
    peak = max(peak, running)
    await asyncio.sleep(0.001)
    running -= 1
    return f"file-{n}"

async def main() -> None:
    files = await gather_limit(*(download(n) for n in range(20)), limit=5)
    assert files[:2] == ["file-0", "file-1"]
    assert peak == 5

asyncio.run(main())
```

On the first exception the other awaitables are cancelled, coroutines that never started are closed, and the exception is raised. Pass `return_exceptions=True` to collect errors in the list instead:

```python
import asyncio
from python_wrap.aio import gather_limit

async def parse(text: str) -> int:
    return int(text)

async def main() -> None:
    results = await gather_limit(parse("1"), parse("x"), limit=2, return_exceptions=True)
    assert results[0] == 1
    assert isinstance(results[1], ValueError)

asyncio.run(main())
```

Tasks and futures are accepted too, but they are already running when you pass them, so `limit` cannot delay them; pass coroutines to get the cap.

## gather_settled

When a partial result is useful (fanning out across shards or microservices), `gather_settled(*awaitables, limit=None, timeout=None)` runs every awaitable without failing early and returns a `SettledResult` of `SettledItem(index, value, error)` records in input order. With `timeout=`, unfinished awaitables are cancelled and recorded as `TimeoutExpired` while completed ones keep their values.

```python
import asyncio
from python_wrap import gather_settled

async def fetch(n: int) -> str:
    if n == 1:
        raise ConnectionError("shard 1 down")
    return f"shard-{n}"

async def main() -> None:
    settled = await gather_settled(fetch(0), fetch(1), fetch(2), limit=2, timeout=5.0)
    assert not settled.all_ok and settled.any_ok
    assert settled.values() == ["shard-0", "shard-2"]
    assert [(i, type(e).__name__) for i, e in settled.errors()] == [(1, "ConnectionError")]
    assert settled.raise_if_empty() == ["shard-0", "shard-2"]

asyncio.run(main())
```

Use `settled.ok_items`, `settled.failed_items`, `settled.raise_if_empty()`, or `settled.raise_if_any_failed()` to inspect or enforce thresholds.

## map_async and amap_iter

`map_async(fn, items, limit=...)` calls `fn` on every item with at most `limit` calls in flight, and returns the list of results. `items` may be a normal or an async iterable, and it is read **lazily**: an item is pulled only when a slot is free, so a generator of a million rows never sits in memory as a million tasks.

```python
import asyncio
from python_wrap.aio import map_async

async def rows():
    for i in range(100):
        yield {"id": i}

async def save(row: dict[str, int]) -> int:
    await asyncio.sleep(0)
    return row["id"]

async def main() -> None:
    ids = await map_async(save, rows(), limit=8)
    assert ids == list(range(100))

asyncio.run(main())
```

`ordered=False` returns results in completion order instead. If a call fails, the others are cancelled and the error is raised (unless `return_exceptions=True`).

`amap_iter` is the streaming version: it yields results as they are ready, which also works with infinite inputs.

```python
import asyncio
from contextlib import aclosing
from itertools import count
from python_wrap.aio import amap_iter

async def square(n: int) -> int:
    await asyncio.sleep(0)
    return n * n

async def main() -> None:
    found = []
    async with aclosing(amap_iter(square, count(), limit=4)) as squares:
        async for value in squares:
            if value > 50:
                break
            found.append(value)
    assert found == [0, 1, 4, 9, 16, 25, 36, 49]

asyncio.run(main())
```

* `ordered=True` (default) yields in input order. Results that finish early wait in a buffer, and buffered results count towards `limit`, so memory stays bounded; a slow item holds back the ones after it. An error is raised when its turn comes.
* `ordered=False` yields each result as soon as it finishes.

Breaking out of the loop, calling `aclose()` or cancelling the consumer cancels and awaits every call still in flight. Wrap the generator in `contextlib.aclosing` (as above) so this happens immediately instead of whenever the generator is garbage-collected. The input iterable is yours: `amap_iter` does not close it.

## race

Start every awaitable and return the first **successful** result. The losers are cancelled and awaited before `race` returns. A contestant that raises does not end the race; the others keep going.

```python
import asyncio
from python_wrap.aio import race

async def from_cache() -> str:
    raise LookupError("cache miss")

async def from_replica() -> str:
    await asyncio.sleep(0.01)
    return "replica"

async def from_primary() -> str:
    await asyncio.sleep(1)
    return "primary"

async def main() -> None:
    assert await race(from_cache(), from_replica(), from_primary(), timeout=5) == "replica"

asyncio.run(main())
```

* With `timeout=`, `TimeoutExpired` (a `TimeoutError`) is raised if nobody succeeds in time. The timeout runs on **real time**: `fast_mode()` and `fake_clock()` do not shorten it.
* If every contestant fails, `RaceFailed` is raised with all the errors, in input order, in `.exceptions`. On Python 3.11+ `RaceFailed` is also an `ExceptionGroup`, so `except* LookupError:` works; on 3.10 it is a plain `PythonWrapError`. Catching `RaceFailed` works on every version.

```python
import asyncio
from python_wrap.aio import RaceFailed, race

async def broken(name: str) -> str:
    raise ConnectionError(name)

async def main() -> None:
    try:
        await race(broken("a"), broken("b"))
    except RaceFailed as exc:
        assert [str(e) for e in exc.exceptions] == ["a", "b"]

asyncio.run(main())
```

!!! warning "Use race for idempotent work"
    The losers may already have done part of their job when they are cancelled. For staggered, retry-style parallelism on one function, see [Hedge](../resilience/hedge.md).

## run_sync

Run async code from a sync entry point (a CLI command, a script, a test helper). It is `asyncio.run` with a friendlier call form:

```python
import asyncio
from python_wrap.aio import run_sync

async def fetch_total(a: int, b: int) -> int:
    await asyncio.sleep(0)
    return a + b

assert run_sync(fetch_total, 2, 3) == 5
assert run_sync(fetch_total(4, 5)) == 9
```

There is deliberately **no nested-event-loop magic**. Called while an event loop is running in the current thread, `run_sync` raises `RuntimeError` (and closes the coroutine so you get no "never awaited" warning). Inside async code, `await` instead; from sync code that runs inside a loop, move the sync code to a thread with `asyncio.to_thread`.

## Streaming: `iter_timeout` and `retry_iter`

`python_wrap.streaming` (also importable from top-level `python_wrap`) provides timeout and retry wrappers for both sync and async generators and iterables:

- **`iter_timeout(source=None, *, first_item=None, item_gap=None, total=None)`** raises `TimeoutExpired` when a stream takes too long before the first item, between items, or overall (an active `deadline()` also applies), and closes the underlying iterator (`close()` / `aclose()`). Works directly on an iterable or as a decorator on a generator function.
- **`retry_iter(*, max_attempts=3, delay=0.5, backoff=2.0, max_delay=30.0, jitter="equal", on=Exception, retry_if=None, before_first_only=True)`** restarts a sync or async generator function on failure. By default (`before_first_only=True`), only failures before the first yielded item are retried so no item is duplicated; pass `before_first_only=False` to restart from scratch mid-stream. Waits respect `fast_mode()` and `fake_clock()`.

```python
import asyncio
from python_wrap import iter_timeout, retry_iter

attempts = 0

@iter_timeout(first_item=1.0, item_gap=0.5, total=10.0)
@retry_iter(max_attempts=3, delay=0, on=ConnectionError)
async def stream_events():
    global attempts
    attempts += 1
    if attempts == 1:
        raise ConnectionError("connect failed before first item")
    for i in range(3):
        yield i

async def main() -> None:
    items = [x async for x in stream_events()]
    assert items == [0, 1, 2] and attempts == 2

asyncio.run(main())
```

## Testing

The `race` timeout runs on real time even under `fast_mode()` and `fake_clock()`. The helpers add no events of their own.

## See also

- [Bulkheads](bulkheads.md) (including the warning about bulkheads inside a global limit), [run_in_thread](run-in-thread.md), [Hedge](../resilience/hedge.md)
- [Async and methods](../../get-started/async-and-methods.md)
- [API reference](../../api/aio.md) and [Streaming API](../../api/streaming.md)
