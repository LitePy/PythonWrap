# Framework request and task context

The adapters are optional imports. Install Flask, FastAPI/Starlette, Django, or Celery in
your application as usual; python-wrap has no runtime dependency on any of them.
They bind context and an optional **cooperative** deadline. They do not cancel an entire
request or task, replace framework logging, or start periodic jobs at import.

Attach `ContextFilter` to application log handlers if you want the bound fields on all
records; see [production observability](../features/observability/production.md).

To pass a request budget between services, enable `trust_deadline_header=True` on the
web adapter and `HttpPolicy(propagate=True)` on the outbound HTTP client. The client
sends the request id and remaining budget in milliseconds; the receiver uses the
smaller of that value and its own `budget`. Trust the inbound deadline only when the
caller is trusted. `set_headers(request_id=..., deadline=...)` in
`python_wrap.propagation` changes the header names for both sides. Trace context is
handled by OpenTelemetry instrumentation separately.

## Flask

<!-- skip -->
```python
from flask import Flask, g
from python_wrap.flask import init_app

app = Flask(__name__)
init_app(app, user=lambda: getattr(g, "user_id", "-"), budget=30,
         health_path="/health/dependencies")
```

`before_request` binds `request_id` from a valid `X-Request-ID` header or a generated id,
and the optional user resolver. `teardown_request` restores the prior context even when
the view fails. Repeated initialization on the same app is a no-op. `health_path` is
optional; omit it if the app should not expose dependency state.

## FastAPI and Starlette

<!-- skip -->
```python
from fastapi import FastAPI
from python_wrap.fastapi import install

app = FastAPI()
install(app, budget=30, health_path="/health/dependencies")
```

The pure ASGI middleware covers HTTP dispatch and streaming, and restores context after
errors or cancellation. Non-HTTP scopes pass through unchanged. `user=` may be a callable
of the ASGI scope; an awaitable result is awaited. Install before startup. A health route
is added only when requested; Starlette users can use `ContextMiddleware` directly and
mount their own authorized view.

## Django

<!-- skip -->
```python
MIDDLEWARE = [
    "python_wrap.django.ContextMiddleware",
    # ...the application's other middleware...
]
```

The middleware supports sync and async dispatch. It binds a request id and, when present,
the authenticated user's primary key. Put it after authentication middleware when the
user field is needed. A configured factory can pass `budget=` and `user=` to the middleware
constructor. Context covers view dispatch; streaming iterator code should bind its own
context. A custom health view can return `health.report()` under your application's
normal authorization rules.

## Celery

<!-- skip -->
```python
from celery import Celery
from python_wrap.celery import install

app = Celery("worker")
context_handle = install(app, use_soft_deadline=True)
# During shutdown, if uninstalling the integration:
context_handle.close()
```

Task pre/post-run signals bind `task_id` and `task_name` and restore the previous context.
With `use_soft_deadline=True`, the task's configured soft limit becomes a cooperative
budget for python-wrap retry/timeout code; Celery retains ownership of actual task time
limits. Signal handlers are scoped to this app. Installation returns a disconnect handle
and repeated installation reuses the active handle.
Published tasks carry the current request id. Pass `inherit_deadline=True` to `install`
when a task should stop within the caller's remaining budget; it is off by default
because most queued tasks must continue after the request ends.

What is propagated:

- `x_request_id`: the publisher's bound request id. The worker binds it again, so the
  task's log lines carry the same `request_id`. A header the caller sets explicitly is kept.
  The task's log context has `request_id_inherited`: `True` when the header arrived,
  `False` when the task was published outside a request.
- `x_deadline_at` (only with `inherit_deadline=True`): the publisher's deadline as an
  absolute wall-clock time. The worker runs the task under the smaller of that remaining
  time and its own time limit; a deadline that has already passed gives a zero budget.

Clock skew: the inherited deadline is compared with the worker's clock, so the hosts'
clocks must be synchronised (NTP or the platform equivalent). A worker clock that runs
ahead of the publisher's shortens the task's budget by the difference; one that runs
behind lengthens it. python-wrap does not correct for skew. A few seconds of drift is a
few seconds of budget, so keep it small relative to the deadlines you send.

The header and budget behaviour is checked against a real Celery worker in
`tests/test_celery_real_worker.py` (embedded solo-pool worker, in-memory broker).

### Retrying tasks with Celery and python-wrap together

Keep the two retry layers apart: python-wrap's in-process `retry` handles short blips
inside one task run (seconds), and Celery's task retry re-queues the task for longer
outages (minutes), surviving worker restarts. `retry_task` gives Celery's layer the same
schedule rules, and uses the wait a dependency asked for (`CircuitOpenError.retry_after`,
`RateLimitExceeded.retry_after`, a `Retry-After` header) instead of guessing:

<!-- skip -->
```python
from python_wrap import CircuitOpenError, retry, timeout
from python_wrap.celery import retry_task, shared_breaker

vendor_breaker = shared_breaker("vendor-a", redis_client, failure_threshold=5)


@vendor_breaker
@retry(max_attempts=3, delay=0.5, on=ConnectionError)
@timeout(10)
def fetch_report(day: str) -> bytes: ...


@app.task(bind=True, max_retries=5)
def import_day(self, day: str) -> None:
    try:
        store(fetch_report(day))
    except (ConnectionError, CircuitOpenError) as exc:
        retry_task(self, exc, delays=[60, 300, 900])
```

Prefer this over `autoretry_for=` for dependency errors: `autoretry_for` retries with
its own backoff and cannot see the breaker's `retry_after`. If you do use
`autoretry_for`, leave `CircuitOpenError` out of it so an open circuit re-queues with
`retry_task`'s countdown rather than immediately.

Prefork workers each hold their own in-process breaker state, so without a shared
backend every child probes a dead dependency separately. `shared_breaker` stores the
state in Redis (or any state backend) under one stable name per dependency; see
[multi-process breakers](../features/resilience/multi-process-breakers.md).

### Late acknowledgement, redelivery and the visibility timeout

With `acks_late=True` a task is delivered again after a worker dies, and a task that runs
longer than a Redis/SQS broker's `visibility_timeout` is delivered again while it still runs.
Three helpers cover the interactions:

<!-- skip -->
```python
from python_wrap.celery import check_visibility, idempotent_task, install, resilient_task

install(app)  # soft limit, else hard limit minus hard_margin=5 s, becomes the deadline


@app.task(bind=True, acks_late=True, max_retries=8, time_limit=300)
@idempotent_task(scope="delivery", store=result_store)  # RedisStore(client, "tasks:", fail_open=False)
@resilient_task(vendor_policy, delays=[30, 120, 600])
def sync_orders(self, account_id: int) -> None: ...
```

- `resilient_task(policy)` runs the body through the policy and calls `retry_task` for
  `CircuitOpenError`, `RateLimitExceeded` and `BulkheadFull`, using the error's `retry_after`
  as the countdown. With `requeue_when_limited=True` (default) a blocking limiter raises
  instead of sleeping, so the task waits in the queue and never holds a worker slot.
- `idempotent_task(scope=..., store=..., ttl=...)` runs the body once per key. `scope="delivery"`
  keys on the task's id, so redeliveries and retries of one task run once while two tasks with
  the same arguments each run. `scope="arguments"` keys on task name plus arguments (the 0.4.x
  default, with a `FutureWarning`; it becomes `"delivery"` in 0.5.0). `key=` overrides both.
  A delivery that finds the task running is re-queued after about `requeue_delay` seconds (with
  jitter); those re-queues are counted in the message headers and do not use the task's own
  `max_retries` by default. An explicit `max_retries=` uses Celery's standard retry counting.
  After `requeue_limit` of them (default enough for a crashed owner's lease to
  expire) the call raises `AlreadyRunning`. Use a shared store for a fleet.
  The lease is `lease_ttl=60` seconds by default and renewed while the body runs, so a crashed
  owner frees it quickly.
- `check_visibility(policy, visibility_timeout)` reports PW023 for blocking limiters,
  unbounded bulkhead queues and retry `max_time` and an `idempotent_task` lease longer than the visibility timeout.

### Idempotent tasks: what runs twice, what does not

`idempotent_task` with `scope="delivery"` is the default to reach for. The table covers the
cases that matter; a crash between an external effect and its recorded result is the one case
that can still run an effect twice (see the transactional store for that).

| Situation | `scope="delivery"` | `scope="arguments"` (0.4.x default) |
|---|---|---|
| Broker delivers one task id twice (late ack, visibility timeout) | runs once | runs once |
| Application retries a task after a failure (same id) | runs (a failed run stores no result) | runs (same) |
| Same task id delivered again while the first run is still going | re-queued, then the stored result | re-queued, then the stored result |
| Periodic job, same arguments, new task id each time | runs every time | runs once per `ttl` (skips the repeats) |
| Two independent calls with the same arguments, new ids | both run | the second returns the first result |
| Worker killed mid-run, task redelivered later | runs after the lease expires (the lease is 60 s by default) | same |
| Direct call, no task id (tests, eager calls) | `TypeError`: pass `key=` | runs |
| External effect done, worker killed before the result is stored | runs the effect again | runs the effect again |

<!-- skip -->
```python
from python_wrap.celery import idempotent_task


@app.task(bind=True, acks_late=True)
@idempotent_task(scope="delivery", ttl="10m")  # one run per task id, however often delivered
def sync_orders(self, account_id: int) -> None: ...
```

## Worker lifecycle

Create database engines and backend clients in worker initialization when their libraries
require it. On POSIX, python-wrap resets its registered local locks and in-flight cache/
singleflight coordination in the child. A periodic loop inherited from the parent is
stopped and must be started explicitly in the child. A buffered writer discards inherited
pending records to avoid duplicate submissions. Neither adapter automatically launches
application background work after fork.

See [Flask API](../api/flask.md), [ASGI API](../api/fastapi.md),
[Django API](../api/django.md), and [Celery API](../api/celery.md).
