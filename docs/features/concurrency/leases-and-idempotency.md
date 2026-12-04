# Leases, single-instance work, and idempotency

Use a lease to exclude overlapping work, and idempotency to remember completed results.
They address different parts of repeated task delivery.

## One call at a time

```python
from python_wrap import LocalLease, single_instance

backend = LocalLease()

@single_instance(key="nightly-import", backend=backend, ttl=60, renew=False)
def import_once_at_a_time() -> str:
    return "imported"

assert import_once_at_a_time() == "imported"
```

The default backend is in-process. `wait=False` raises `AlreadyRunning` immediately.
`wait=True` waits for the lease, optionally bounded by `timeout=`. An explicit `key=`
string coordinates all calls under that key; a callable can derive the key from arguments.
When omitted, a key is derived from the function and its bound arguments; use an explicit
key for service objects or arguments that cannot be serialized deterministically.

`Lease` is also a sync/async context manager. Each context is single-use, cannot be
entered concurrently, and must not cross a fork. Sync backends run async lease I/O in a
worker thread. An async backend such as `AsyncRedisLock` awaits every round trip (acquire,
heartbeat renewal, release and `check_async`) on the event loop, with no thread. Using an
async backend with a synchronous `with` or `check()` raises `TypeError`. Likewise,
`@idempotent` on an `async def` function awaits an `AsyncCacheStore` directly, such as
`AsyncRedisStore(..., on_backend_error="raise")` or `AsyncMemoryStore`; an `AsyncRedisStore` gets a
matching `AsyncRedisLock` automatically. Cancellation cleanup waits for already-started
client I/O to settle and releases an acquired token; clients therefore need finite I/O
timeouts. By default a heartbeat renews the lease while the function runs. A lost lease
raises `LeaseLost` on otherwise successful completion; an existing function exception or
cancellation is preserved.

<!-- skip -->
```python
import redis.asyncio
from python_wrap.coordination import AsyncRedisLock, Lease

client = redis.asyncio.Redis()

async def nightly_report() -> None:
    async with Lease("nightly-report", backend=AsyncRedisLock(client), ttl=30):
        await build_report()
```

`AsyncRedisLock` uses the same script and keys as `RedisLock`, so sync and async
processes contend for the same lease.

## Redis and SQL backends

<!-- skip -->
```python
import redis
from python_wrap import RedisLock, single_instance

client = redis.Redis(socket_timeout=2, socket_connect_timeout=2)
leases = RedisLock(client, prefix="myapp:leases:")

@single_instance(key="fixtures-import", backend=leases, ttl=900, renew=True)
def import_fixtures():
    return run_import()
```

Redis acquisition, renewal and release check a unique owner token atomically, using
Redis's clock. An expired owner cannot unlock its successor. A `RedisSemaphore` uses the
same lease protocol with a capacity greater than one; [Bulkhead](shared-limits.md#shared-bulkheads)
exposes that behavior for function calls.

`PgAdvisoryLock(engine)` and `SqlAppLock(engine)` accept a SQLAlchemy engine and hold a
dedicated session connection while the lease is held. SQL session locks last for the
session rather than a wall-clock TTL. Capacity must be one. Create engines after a fork
when possible. If a preloading server creates the engine before forking, the child's
first lock operation opens a fresh pool. The child retains references to the inherited
pool and connections so driver finalizers cannot interfere with the parent's sessions.
A lease the parent holds stays with the parent. The child's `release` for that token
returns `False`. An engine without `dispose` raises `RuntimeError` in a child. Use client/database
timeouts. Unlock failures invalidate the dedicated connection rather than returning a
potentially locked session to its pool. These adapters need your application's SQLAlchemy
installation and database driver; python-wrap does not install them.

!!! warning "A lease is not a transaction"
    Pausing longer than a lease TTL, losing connectivity, or crashing can let another
    worker proceed while old external work is still running. Renewal reduces that risk
    but cannot provide exactly-once side effects. Use database idempotency keys,
    transactional outboxes, or downstream fencing when writes require that guarantee.

## Idempotency

```python
from python_wrap import idempotent

calls = []

@idempotent(key=lambda file_id: f"import:{file_id}", ttl="1d")
def import_file(file_id: str):
    calls.append(file_id)
    return {"imported": file_id}

assert import_file("a") == import_file("a") == {"imported": "a"}
assert calls == ["a"]
```

A successful result, including None, is retained for `ttl`. A failure is not cached and
releases the lease. Duplicates during execution follow `in_progress=`: `"raise"`,
`"wait"`, or `"return_none"`. `lease_ttl` controls in-progress ownership independently
of result retention; renewal is automatic. For waits, `timeout=` bounds acquisition.

Cross-process behavior needs **both** shared result storage and shared lease ownership.
`RedisStore(on_backend_error="raise")` automatically supplies a matching `RedisLock` when
`backend=` is omitted. Other shared stores need an explicit shared lease backend;
you can also pass one to choose a separate Redis lease namespace. A distributed lease
with the default local result store is rejected. Backend write failures must propagate,
so fail-open result stores are rejected.

<!-- skip -->
```python
from python_wrap import RedisLock, RedisStore, idempotent

@idempotent(key=lambda event: f"event:{event['id']}", ttl="1d",
            store=RedisStore(client, "myapp:idempotency:", on_backend_error="raise"),
            backend=RedisLock(client, "myapp:idempotency-leases:"),
            in_progress="wait", timeout=30)
def handle_event(event):
    return apply_event(event)
```

Ownership is checked and extended immediately before publishing a result. A generic
result store cannot atomically fence a write to current lease ownership: if a client
write stalls beyond lease expiry, an old worker may publish a stale result. Client I/O
timeouts should be shorter than the lease. A crash after the external effect but before
the result is stored can replay that effect. Use an external transaction, fencing protocol,
or downstream idempotency key when either gap matters.

## Results in your own database

`SqlResultStore(engine)` keeps idempotency results in a table of your application's
own database, through a SQLAlchemy `Engine`. It works the same on PostgreSQL, SQL Server
and SQLite. The table is never created for you: `SqlResultStore.ddl("postgresql")`
(or `"mssql"` or `"sqlite"`) returns the CREATE TABLE and CREATE INDEX statements, and
you run them in a migration. Call `store.purge_expired()` from a scheduled job to delete
expired rows. Use `SqlResultStore(engine, clock="database")` to compare and assign
expiry on the server clock. Both clock modes store Unix milliseconds. For new tables,
`SqlResultStore.ddl(dialect, layout="sequential")` creates a sequential primary key and
a unique index on the digest. The default hash layout remains compatible with existing tables.

When the function writes to the same database, pass `connection=` with a callable that
returns the SQLAlchemy `Connection` in use. The key is then recorded in your transaction,
so the key and the write commit or roll back together. A retry after a crash runs once.
Async functions use a SQLAlchemy `AsyncConnection` returned by the provider.
A plain `SqlResultStore` also accepts an async engine for async decorated functions.

<!-- skip -->
```python
import sqlalchemy
from python_wrap import SqlResultStore, idempotent

engine = sqlalchemy.create_engine("postgresql+psycopg://app@db/orders")
store = SqlResultStore(engine)

def place_order(conn, order_id: str, sku: str) -> str:
    @idempotent(key=f"order:{order_id}", store=store, connection=lambda: conn)
    def write() -> str:
        conn.execute(sqlalchemy.text("INSERT INTO orders (id, sku) VALUES (:i, :s)"), {"i": order_id, "s": sku})
        return order_id
    return write()

with engine.begin() as conn:
    place_order(conn, "o-17", "widget")
```

SQLite needs one extra setup step. Python's sqlite3 driver does not emit BEGIN, which
breaks savepoints. Use SQLAlchemy's documented recipe: a `connect` event that sets
`dbapi_connection.isolation_level = None`, and a `begin` event that runs
`conn.exec_driver_sql("BEGIN")`. With aiosqlite, register these events on
`async_engine.sync_engine`.

See [coordination API](../../api/coordination.md), [idempotency API](../../api/idempotency.md),
and [fork behavior](../../project/migration-0.3.md#forked-workers).
