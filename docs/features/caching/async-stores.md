# Async cache stores

`memoize(store=RedisStore(...))` calls its store synchronously. On an asyncio event
loop (a FastAPI service, say) every cache read and write is then a blocking network
round trip that stalls every other request. `amemoize` is the native async path: its
stores are coroutines, so Redis I/O awaits instead of blocking.

## A runnable example

`AsyncMemoryStore` is the default store. Concurrent misses for the same key share one
computation (`singleflight`), exceptions are never cached, and cancelling one waiter does
not cancel the shared work for the others.

```python
import asyncio
from python_wrap.async_cache import amemoize

executions = 0

@amemoize(ttl=60)
async def load_profile(user_id: int) -> dict:
    global executions
    executions += 1
    await asyncio.sleep(0.01)
    return {"id": user_id}

async def main() -> None:
    results = await asyncio.gather(*(load_profile(1) for _ in range(10)))
    assert results == [{"id": 1}] * 10
    assert executions == 1
    assert load_profile.cache_info().hits == 9
    await load_profile.cache_delete(1)
    await load_profile.cache_clear()

asyncio.run(main())
```

Options: `ttl`, `key`, `store`, `cache_none`, `copy_result`, `singleflight`, `stale_ttl`,
`cache_exceptions`, `exception_ttl` and `logger`. The wrapper exposes `await cache_clear()`,
`await cache_delete(*args, **kwargs)` and
`cache_info()`. `amemoize` raises `TypeError` for non-async functions; use `memoize`
there. It emits the same `cache.hit` and `cache.miss` events as `memoize`, and honours
`python_wrap.testing.disable_caching()` and `fake_clock`.

## Stale values and cached exceptions

With `stale_ttl`, an entry older than `ttl` is still served for `stale_ttl` more seconds
while one background task refreshes it. A failed refresh keeps the stale value, logs a
WARNING and emits `cache.refresh_failed`; serving stale emits `cache.stale`. Exceptions
listed in `cache_exceptions` are stored and re-raised on hits for `exception_ttl` seconds
(default `ttl`). `asyncio.CancelledError` is never cached, and cached exceptions are never
served stale. A shared store needs a codec that can encode the exception, which JSON
cannot. `stale_ttl` without `ttl` raises `ValueError`.

```python
import asyncio
from python_wrap.async_cache import amemoize

@amemoize(ttl=30, stale_ttl=300)
async def load_rate(currency: str) -> float:
    await asyncio.sleep(0.01)
    return 1.08

assert asyncio.run(load_rate("EUR")) == 1.08
```

## Redis with FastAPI

`AsyncRedisStore` takes a `redis.asyncio` client. python-wrap does not import or install
`redis`. Use a separate prefix for each cached function.

<!-- skip -->
```python
import redis.asyncio as redis
from fastapi import FastAPI
from python_wrap.async_cache import AsyncRedisStore, amemoize, json_codec

client = redis.Redis(socket_timeout=2, socket_connect_timeout=2)
dumps, loads = json_codec()
store = AsyncRedisStore(client, "myapp:price:v1:", dumps=dumps, loads=loads)

app = FastAPI()

@amemoize(ttl=300, store=store)
async def price(sku: str) -> dict:
    return await load_price(sku)

@app.get("/price/{sku}")
async def get_price(sku: str) -> dict:
    return await price(sku)
```

By default Redis connection or server errors are logged and treated as misses
(`on_backend_error="allow"`); pass `on_backend_error="raise"` to raise. An unencodable key raises `TypeError`
and is not treated as a store outage. A stored value that cannot be decoded is a miss
(`cache.rejected`, `reason="decode"`). See [stores and credentials](stores-and-credentials.md#failure-modes). `clear()` scans only this store's prefix and deletes in
batches with `UNLINK`.

With several processes sharing the store, add `lock=AsyncRedisLock(client)` so only one
process computes a missing entry, and `ttl_jitter` so entries do not expire together. Use
`tags=` with `await ainvalidate_tags(...)` to expire related entries. The options are
`lock`, `lock_ttl`, `lock_wait`, `tags` and `ttl_jitter`. See
[shared caches](stores-and-credentials.md#many-processes-stampedes-tags-and-jitter).

## A synchronous store from async code

`memoize(store=RedisStore(...))` on an `async def` function calls the store on the event
loop, so every Redis round trip blocks it. When only a synchronous client is available,
wrap the store in `ThreadedStore` and use `amemoize`: each call then runs in a worker
thread (or in the `executor=` you pass).

```python
import asyncio

from python_wrap import ThreadedStore, amemoize


class DictStore:  # stands in for RedisStore(redis.Redis(...), prefix="price:")
    def __init__(self) -> None:
        self.data: dict[object, object] = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, entry, ttl):
        self.data[key] = entry

    def delete(self, key):
        return self.data.pop(key, None) is not None

    def clear(self):
        self.data.clear()

    def __len__(self):
        return len(self.data)


@amemoize(ttl=60, store=ThreadedStore(DictStore()))
async def price(sku: str) -> int:
    return len(sku)


assert asyncio.run(price("abc")) == 3
```

Prefer `AsyncRedisStore` with a `redis.asyncio` client when you can: it needs no
threads.

## Serialization and trust

Entries are stored as `(value, expires_at)` pairs. The default serializer is pickle,
and unpickling bytes an attacker can write to Redis can execute arbitrary code, so use
pickle only with a Redis instance you fully trust. For anything else pass
`json_codec()`; values must then be JSON-serializable and tuples come back as lists.
