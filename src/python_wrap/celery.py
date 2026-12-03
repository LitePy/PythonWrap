"""Celery integration: task context, Celery-aware retry countdowns and shared breakers.

Provisional: may change in a minor release; target 0.5.0.

Imported only when used; Celery itself is never imported at module level.

Two layers of retry exist in a Celery app: python-wrap's in-process `retry` (fast, a
few seconds, inside one task run) and Celery's own task retry (re-queued, minutes,
survives worker restarts). `retry_countdown` and `retry_task` make the second layer
follow the same schedule rules (explicit delays, exponential backoff with a cap, and
the dependency's own ``retry_after`` from `CircuitOpenError`, `RateLimitExceeded` or a
``Retry-After`` header). `shared_breaker` builds a breaker whose state is shared by all
prefork children, which otherwise each keep their own.
"""

from __future__ import annotations

import contextvars
import warnings
from collections.abc import Sequence
from typing import Any, NoReturn

from python_wrap import _fork
from python_wrap._integration import scope

__all__ = [
    "TaskContext",
    "check_visibility",
    "idempotent_task",
    "install",
    "resilient_task",
    "retry_countdown",
    "retry_task",
    "shared_breaker",
]


class TaskContext:
    """Signal subscription handle; close disconnects only this app's handlers."""

    def __init__(
        self,
        app: Any,
        *,
        use_soft_deadline: bool = True,
        hard_margin: float = 5.0,
        inherit_deadline: bool = False,
    ) -> None:
        import importlib

        signals = importlib.import_module("celery.signals")
        task_postrun, task_prerun = signals.task_postrun, signals.task_prerun

        self.app, self.use_soft_deadline = app, use_soft_deadline
        self.hard_margin, self.inherit_deadline = hard_margin, inherit_deadline
        signals.before_task_publish.connect(self._publish, weak=False)
        self.closed = False
        self._active = 0
        self._lock = _fork.ForkSafeLock()
        self._scopes: contextvars.ContextVar[tuple[Any, ...]] = contextvars.ContextVar(
            "python_wrap_task_scopes", default=()
        )
        task_prerun.connect(self._before, weak=False)
        task_postrun.connect(self._after, weak=False)
        _fork.register(self)

    def _reset_after_fork(self) -> None:
        self._scopes.set(())
        self._active = 0

    def _publish(self, sender: Any = None, headers: Any = None, **kw: Any) -> None:
        """Copy the request id (and, if enabled, the absolute deadline) into task headers."""
        if headers is None:
            return
        sender_app = getattr(sender, "app", None)
        if sender_app is not None and sender_app is not self.app:
            return
        import time

        from python_wrap.deadline import remaining
        from python_wrap.logs import current_log_context

        request_id = current_log_context().get("request_id")
        if request_id:
            headers.setdefault("x_request_id", str(request_id))
        left = remaining()
        if self.inherit_deadline and left is not None:
            headers.setdefault("x_deadline_at", time.time() + left)

    def _before(
        self, sender: Any = None, task_id: str | None = None, task: Any = None, **kw: Any
    ) -> None:
        task = task if task is not None else sender
        if getattr(task, "app", None) is not self.app:
            return
        with self._lock:
            if self.closed:
                return
            self._active += 1
        budget = getattr(task, "soft_time_limit", None) if self.use_soft_deadline else None
        limits = getattr(getattr(task, "request", None), "timelimit", None)
        if self.use_soft_deadline and limits and len(limits) > 1 and limits[1] is not None:
            budget = limits[1]
        if self.use_soft_deadline and budget is None:
            # Only a hard limit: stop cooperatively a little before the worker kills the task.
            hard = (
                limits[0] if limits and limits[0] is not None else getattr(task, "time_limit", None)
            )
            if hard:
                budget = max(hard - self.hard_margin, hard * 0.5)
        request = getattr(task, "request", None)
        fields: dict[str, Any] = {
            "task_id": task_id,
            "task_name": getattr(task, "name", None),
        }
        inherited = _header(request, "x_request_id")
        fields["request_id_inherited"] = bool(inherited)
        if inherited:
            from python_wrap._integration import request_id

            fields["request_id"] = request_id(inherited)
        deadline_at = _header(request, "x_deadline_at")
        if self.inherit_deadline and isinstance(deadline_at, (int, float)):
            import time

            left = max(deadline_at - time.time(), 0.0)
            budget = left if budget is None else min(budget, left)
        try:
            stack = scope(fields, budget)
        except BaseException:
            with self._lock:
                self._active -= 1
                disconnect = self.closed and self._active == 0
            if disconnect:
                self._disconnect_after()
            raise
        self._scopes.set((*self._scopes.get(), (task_id, stack)))

    def _after(
        self, sender: Any = None, task: Any = None, task_id: str | None = None, **kw: Any
    ) -> None:
        task = task if task is not None else sender
        if getattr(task, "app", None) is not self.app:
            return
        stacks = self._scopes.get()
        if stacks and stacks[-1][0] == task_id:
            self._scopes.set(stacks[:-1])
            try:
                stacks[-1][1].close()
            finally:
                with self._lock:
                    self._active -= 1
                    disconnect = self.closed and self._active == 0
                if disconnect:
                    self._disconnect_after()

    def _disconnect_after(self) -> None:
        import importlib

        importlib.import_module("celery.signals").task_postrun.disconnect(self._after)

    def close(self) -> None:
        """Refuse future tasks; active task contexts still restore at postrun."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            disconnect = self._active == 0
        import importlib

        signals = importlib.import_module("celery.signals")
        signals.task_prerun.disconnect(self._before)
        signals.before_task_publish.disconnect(self._publish)
        if disconnect:
            self._disconnect_after()


def install(
    app: Any,
    *,
    use_soft_deadline: bool = True,
    hard_margin: float = 5.0,
    inherit_deadline: bool = False,
) -> TaskContext:
    """Bind task_id/name and a deadline from the task's time limit around task execution.

    The deadline is the soft time limit; with only a hard limit it is the hard limit minus
    ``hard_margin`` seconds (at least half of it), so cooperative code stops before the
    worker kills the task. Published tasks carry the request id in their headers and the
    worker binds it again, so logs from the web request and the task join; the bound
    ``request_id_inherited`` field says whether the header arrived. With
    ``inherit_deadline=True`` the publisher's remaining deadline is sent too and the task
    runs under the smaller of it and its time limit (opt in: most tasks should outlive the
    request that queued them).

    The inherited deadline is an absolute wall-clock time taken from the publisher's host,
    so it is only as accurate as the clocks: a worker clock that runs ahead of the publisher
    shortens the budget by the difference, and one that runs behind extends it. Keep the
    hosts' clocks synchronised (NTP or the platform equivalent) before enabling it; the
    skew is not corrected and a skew of a few seconds is a few seconds of budget.

    Fork-safe python-wrap components reset through their POSIX hooks automatically;
    this adapter never starts background loops or opens backend connections at import.
    """
    existing = getattr(app, "_python_wrap_context", None)
    if existing is not None and not existing.closed:
        return existing  # type: ignore[no-any-return]
    handle = TaskContext(
        app,
        use_soft_deadline=use_soft_deadline,
        hard_margin=hard_margin,
        inherit_deadline=inherit_deadline,
    )
    app._python_wrap_context = handle
    return handle


def retry_countdown(
    task: Any,
    exc: BaseException | None = None,
    *,
    delays: Sequence[float] | None = None,
    delay: float = 5.0,
    backoff: float = 2.0,
    max_delay: float = 600.0,
    jitter: float | str = 0.0,
    respect_retry_after: bool = True,
    hint_jitter: float | None = None,
    min_delay: float = 0.0,
) -> float:
    """Seconds to wait before Celery runs ``task`` again, following python-wrap rules.

    The retry number comes from ``task.request.retries`` (0 on the first failure). A
    wait requested by the failure itself wins: ``exc.retry_after`` (set by
    `CircuitOpenError` and `RateLimitExceeded`) or a ``Retry-After`` header on
    ``exc.response``, capped at ``max_delay``. Otherwise entry ``n`` of ``delays``
    (repeating the last one), or ``delay * backoff ** n`` capped at ``max_delay``, plus
    up to ``jitter`` random seconds.

    Args:
        task: A bound Celery task (``bind=True``) or anything with ``request.retries``.
        exc: The exception that caused the retry.
        delays: Explicit schedule, e.g. ``[10, 60, 300]``.
        delay: First wait for the exponential schedule.
        backoff: Multiplier per retry (>= 1).
        max_delay: Upper bound for every wait.
        jitter: Random extra seconds added to scheduled (not server-requested) waits.
        respect_retry_after: Honour a wait carried by the exception.
        hint_jitter: Proportional jitter added to a hinted wait (``exc.retry_after`` or
            ``Retry-After``); the hint stays a lower bound. ``0`` keeps it exact.
        min_delay: Minimum for a hinted wait, in seconds.

    Returns:
        Non-negative seconds, suitable for ``task.retry(countdown=...)``.

    Raises:
        ValueError: For a negative delay/jitter/max_delay, backoff below 1 or an empty
            ``delays``.

    Example:
        ```python
        from types import SimpleNamespace

        from python_wrap import CircuitOpenError
        from python_wrap.celery import retry_countdown

        task = SimpleNamespace(request=SimpleNamespace(retries=2))
        assert retry_countdown(task, delays=[10, 60, 300]) == 300
        assert retry_countdown(task, CircuitOpenError("open", retry_after=42)) == 42
        ```
    """
    from python_wrap.retry import _compute_delay, _hinted, _validate, retry_after_header

    _validate(1, delay, backoff, max_delay, jitter, None, hint_jitter, min_delay)
    if delays is not None and not delays:
        raise ValueError("delays must not be empty")
    if respect_retry_after and exc is not None:
        hinted = retry_after_header(exc)
        if hinted is not None:
            return _hinted(hinted, max_delay, hint_jitter, min_delay)
    retries = int(getattr(getattr(task, "request", None), "retries", 0) or 0)
    if delays is not None:
        base = float(delays[min(retries, len(delays) - 1)])
    else:
        base = delay * backoff**retries
    return _compute_delay(1, base, 1, max_delay, jitter)


def retry_task(
    task: Any,
    exc: BaseException,
    *,
    max_retries: int | None = None,
    delays: Sequence[float] | None = None,
    delay: float = 5.0,
    backoff: float = 2.0,
    max_delay: float = 600.0,
    jitter: float | str = 0.0,
    respect_retry_after: bool = True,
    hint_jitter: float | None = None,
    min_delay: float = 0.0,
) -> NoReturn:
    """Ask Celery to retry ``task`` later with a `retry_countdown` schedule.

    Raises whatever ``task.retry`` raises (Celery's ``Retry``, or ``exc`` itself once
    ``max_retries`` is exhausted). Use it inside ``except`` in a bound task, typically
    after an in-process `retry` gave up or a breaker is open::

        @app.task(bind=True, max_retries=5)
        def sync_orders(self, account_id):
            try:
                return fetch_orders(account_id)  # decorated with retry + breaker
            except (ConnectionError, CircuitOpenError) as exc:
                retry_task(self, exc, delays=[30, 120, 600])

    Args:
        task: The bound Celery task.
        exc: The failure; re-raised by Celery when retries are exhausted.
        max_retries: Overrides the task's ``max_retries`` when given.
        delays: Passed to `retry_countdown`, as are the remaining options.
        delay: See `retry_countdown`.
        backoff: See `retry_countdown`.
        max_delay: See `retry_countdown`.
        jitter: See `retry_countdown`.
        respect_retry_after: See `retry_countdown`.
        hint_jitter: See `retry_countdown`.
        min_delay: See `retry_countdown`.

    Raises:
        Exception: Always; this function never returns.
    """
    countdown = retry_countdown(
        task,
        exc,
        delays=delays,
        delay=delay,
        backoff=backoff,
        max_delay=max_delay,
        jitter=jitter,
        respect_retry_after=respect_retry_after,
        hint_jitter=hint_jitter,
        min_delay=min_delay,
    )
    options: dict[str, Any] = {"exc": exc, "countdown": countdown}
    if max_retries is not None:
        options["max_retries"] = max_retries
    raise task.retry(**options)


def shared_breaker(name: str, backend: Any, **options: Any) -> Any:
    """A `CircuitBreaker` whose state lives in ``backend``, shared by every worker process.

    Prefork Celery workers (and gunicorn/uvicorn workers) each hold their own in-process
    breaker state, so a dead vendor is probed by every child separately. Give one stable
    ``name`` per dependency and a shared backend: a Redis client (wrapped in
    `RedisBreakerState`), or any object with an ``operate`` method such as
    `RedisBreakerState` or a single-host SQLite state backend.

    Args:
        name: Stable breaker name, identical in every process (e.g. ``"vendor-a"``).
        backend: A Redis client, or a ready breaker state backend.
        **options: Other `CircuitBreaker` options (failure_threshold, on, ...).

    Returns:
        A `CircuitBreaker`.

    Example:
        ```python
        from python_wrap.celery import shared_breaker


        class StateBackend:  # stands in for RedisBreakerState in this example
            def operate(self, breaker, operation, generation=0, trial=False):
                return {"admitted": 1, "state": "closed", "generation": 0, "trial": 0,
                        "wait": 0, "failures": 0, "total_failures": 0,
                        "total_successes": 0, "total_rejected": 0, "opened": 0,
                        "old": "closed"}


        breaker = shared_breaker("vendor-a", StateBackend(), failure_threshold=3)
        assert breaker.name == "vendor-a"
        ```
    """
    from python_wrap.circuit import CircuitBreaker
    from python_wrap.shared import RedisBreakerState

    if not name:
        raise ValueError("shared breakers need a stable, nonempty name")
    state = backend if hasattr(backend, "operate") else RedisBreakerState(backend)
    return CircuitBreaker(name=name, backend=state, **options)


def _header(request: Any, name: str) -> Any:
    """A propagated header from a task request.

    Celery versions differ on where custom message headers appear: as attributes of the
    request object, or only in its ``headers`` mapping. Check both.
    """
    value = getattr(request, name, None)
    if value is None:
        value = (getattr(request, "headers", None) or {}).get(name)
    return value


def _bound(args: tuple[Any, ...], what: str) -> Any:
    if not args or not hasattr(args[0], "request"):
        raise TypeError(f"{what} needs a bound task: use @app.task(bind=True) above it")
    return args[0]


def resilient_task(
    policy: Any = None,
    *,
    requeue_on: tuple[type[BaseException], ...] | None = None,
    delays: Sequence[float] | None = None,
    max_retries: int | None = None,
    requeue_when_limited: bool = True,
    **schedule: Any,
) -> Any:
    """Run a bound task body through ``policy`` and re-queue it when the dependency is busy.

    Place it under ``@app.task(bind=True)``. An open breaker (`CircuitOpenError`), a used-up
    rate limit (`RateLimitExceeded`) or a full bulkhead (`BulkheadFull`) calls `retry_task`
    with the error's own ``retry_after`` as the countdown, so the task waits in the queue
    instead of holding a worker slot. With ``requeue_when_limited`` a limiter that would
    sleep raises instead, so a long wait never keeps a prefork child busy (or outlives the
    broker's visibility timeout).

    Args:
        policy: A `python_wrap.policy.Policy` (or any decorator) applied to the body.
        requeue_on: Exceptions that re-queue; default the three above.
        delays: Fallback countdown schedule when the error carries no ``retry_after``.
        max_retries: Overrides the task's ``max_retries``.
        requeue_when_limited: Make blocking limiters raise instead of sleeping.
        **schedule: Other `retry_countdown` options (``delay``, ``backoff``, ``max_delay``...).

    Example:
        ```python
        from python_wrap.celery import resilient_task

        # @app.task(bind=True, max_retries=8, acks_late=True)
        # @resilient_task(vendor_policy, delays=[30, 120, 600])
        # def sync_orders(self, account_id): ...
        assert callable(resilient_task())
        ```
    """
    from python_wrap import _core
    from python_wrap.errors import BulkheadFull, CircuitOpenError, RateLimitExceeded

    caught = requeue_on or (CircuitOpenError, RateLimitExceeded, BulkheadFull)

    def decorate(func: Any) -> Any:
        body = policy(func) if policy is not None else func

        import functools

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            task = _bound(args, "resilient_task")
            token = _core.no_block.set(True) if requeue_when_limited else None
            try:
                return body(*args, **kwargs)
            except caught as exc:
                retry_task(task, exc, max_retries=max_retries, delays=delays, **schedule)
            finally:
                if token is not None:
                    _core.no_block.reset(token)

        return wrapper

    return decorate


_DEFAULT_SCOPE_WARNED = False
_SCOPES = (None, "delivery", "arguments")


def _warn_default_scope() -> None:
    global _DEFAULT_SCOPE_WARNED
    if _DEFAULT_SCOPE_WARNED:
        return
    _DEFAULT_SCOPE_WARNED = True
    warnings.warn(
        "idempotent_task() without scope= or key= keeps the arguments key in python-wrap "
        "0.4.x; from 0.5.0 the default is scope='delivery' (one run per task id). Pass "
        "scope='arguments' to keep today's behaviour or scope='delivery' to adopt the new "
        "default.",
        FutureWarning,
        stacklevel=3,
    )


def _requeues(task: Any) -> int:
    """How many times this delivery was already re-queued because its key was running."""
    return int(_header(getattr(task, "request", None), "x_pw_requeues") or 0)


def _requeue_delivery(task: Any, error: BaseException, countdown: float, count: int) -> Any:
    # Celery's Task.retry always increments the delivery's own retry count.
    import importlib

    exceptions = importlib.import_module("celery.exceptions")

    request = task.request
    if request.called_directly:
        raise error
    headers = {**(request.headers or {}), "x_pw_requeues": count + 1}
    signature = task.signature_from_request(
        request, countdown=countdown, retries=request.retries, headers=headers
    )
    if not request.is_eager:
        try:
            signature.apply_async()
        except Exception as exc:
            raise exceptions.Reject(exc, requeue=False) from exc
    return exceptions.Retry(exc=error, when=countdown, is_eager=request.is_eager, sig=signature)


def idempotent_task(
    *,
    key: Any = None,
    scope: str | None = None,
    store: Any = None,
    ttl: float | str = "1d",
    backend: Any = None,
    lease_ttl: float | str = 60,
    requeue_delay: float = 30.0,
    requeue_limit: int | None = None,
    max_retries: int | None = None,
) -> Any:
    """Run a bound task once per delivery (``scope="delivery"``) or per arguments, even when
    the broker delivers it twice.

    With late acknowledgement a task is delivered again after a worker dies, and a task that
    outlives the visibility timeout is delivered while it still runs. The result is stored
    under a key; a repeat delivery returns the stored result without running the body, and a
    delivery that arrives while the first still runs is re-queued after about
    ``requeue_delay`` seconds instead of run.

    Scopes:

    - ``"delivery"``: the key is the task's id. Redeliveries and retries of one task run once;
      two tasks with the same arguments (a periodic job) each run. Needs a task id, so the
      task must be delivered by the broker (a direct call raises `TypeError`; pass ``key=``).
    - ``"arguments"``: the key is the task name plus its arguments. Two calls with the same
      arguments within ``ttl`` are one run: use it only for work that is truly repeated by
      content.
    - ``None`` (the 0.4.x default): the arguments key, with a `FutureWarning`. From 0.5.0 the
      default is ``"delivery"``.

    ``key=`` overrides both scopes.

    Waiting for a running or dead owner does not use the task's own retry allowance: the
    re-queue preserves Celery's retry counter and counts its own re-queues in the
    ``x_pw_requeues`` header, up to ``requeue_limit`` (default: enough for a crashed owner's
    lease to expire, ``ceil(lease_ttl / requeue_delay) + 2``). Then `AlreadyRunning` is raised.

    Use a shared ``store`` (``RedisStore(client, prefix, fail_open=False)``) so every worker
    sees the same results; the default is per process. Same crash gap as `idempotent`: an
    external effect and its recorded result are not one atomic step.

    Args:
        key: ``str`` or ``callable(task, *args, **kwargs)``; overrides ``scope``.
        scope: ``"delivery"``, ``"arguments"`` or None (see above).
        store: Result store (see `python_wrap.idempotency.idempotent`).
        ttl: How long a result is kept.
        backend: Shared lease backend (derived from a `RedisStore`).
        lease_ttl: Lease held while the body runs (renewed every third of it). A crashed
            owner's lease frees after this long.
        requeue_delay: Base countdown for a delivery that finds the task running (jittered).
        requeue_limit: Re-queues allowed for one delivery before `AlreadyRunning`.
        max_retries: An explicit override uses Celery's standard retry semantics.
    """
    import functools
    import math

    from python_wrap._runtime import seconds, stable_digest
    from python_wrap.coordination import AlreadyRunning
    from python_wrap.idempotency import idempotent

    if scope not in _SCOPES:
        raise ValueError("scope must be 'delivery', 'arguments' or None")
    if requeue_delay <= 0:
        raise ValueError("requeue_delay must be positive")
    if requeue_limit is not None and requeue_limit < 0:
        raise ValueError("requeue_limit must not be negative")
    lease_seconds = seconds(lease_ttl)
    allowed = (
        requeue_limit if requeue_limit is not None else math.ceil(lease_seconds / requeue_delay) + 2
    )
    if scope is None and key is None:
        _warn_default_scope()

    def derive(task: Any, *args: Any, **kwargs: Any) -> str:
        if isinstance(key, str):
            return key
        if key is not None:
            return str(key(task, *args, **kwargs))
        if scope == "delivery":
            request_id = getattr(getattr(task, "request", None), "id", None)
            if not request_id:
                raise TypeError(
                    "idempotent_task(scope='delivery') needs a task id: the task was called "
                    "directly, not delivered by the broker. Call it with .delay() or "
                    ".apply_async(), or pass key= (or scope='arguments') for a direct call."
                )
            return f"celery:{task.name}:id:{request_id}"
        return f"celery:{task.name}:{stable_digest((args, sorted(kwargs.items())))}"

    def decorate(func: Any) -> Any:
        once = idempotent(key=derive, ttl=ttl, store=store, backend=backend, lease_ttl=lease_ttl)(
            func
        )

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            task = _bound(args, "idempotent_task")
            try:
                return once(*args, **kwargs)
            except AlreadyRunning as exc:
                count = _requeues(task)
                if count >= allowed:
                    raise
                countdown = retry_countdown(
                    task, exc, delays=[requeue_delay], jitter=requeue_delay / 2
                )
                if max_retries is None and callable(getattr(task, "signature_from_request", None)):
                    raise _requeue_delivery(task, exc, countdown, count) from None
                limit = max_retries if max_retries is not None else task.request.retries + 1
                raise task.retry(
                    exc=exc,
                    countdown=countdown,
                    max_retries=limit,
                    headers={"x_pw_requeues": count + 1},
                ) from None

        wrapper.__python_wrap_layer__ = (  # type: ignore[attr-defined]
            "idempotent",
            {"scope": scope or "arguments", "lease_ttl": lease_seconds},
        )
        return wrapper

    return decorate


def check_visibility(target: Any, visibility_timeout: float) -> tuple[Any, ...]:
    """PW023: blocking waits that can outlive the broker's ``visibility_timeout``.

    A task that waits in a blocking limiter or a bulkhead queue holds a worker slot; if it
    runs longer than the visibility timeout (Redis/SQS brokers) the broker delivers it again
    while it still runs. Pass a decorated function or policy and the timeout in seconds.

    Returns:
        A tuple of `python_wrap.doctor.Finding`.
    """
    from python_wrap.doctor import Finding, explain

    found: list[Finding] = []
    for layer in explain(target).layers:
        s = layer.settings
        reason = None
        if layer.role == "limiter" and s.get("block"):
            reason = "a blocking rate limiter can wait without a bound"
        elif layer.role == "bulkhead" and s.get("timeout") is None and s.get("max_waiting") is None:
            reason = "a bulkhead queue with no timeout can wait without a bound"
        elif layer.role == "retry" and (s.get("max_time") or 0) > visibility_timeout:
            reason = f"retry max_time {s['max_time']:g}s exceeds the visibility timeout"
        elif layer.role == "idempotent" and (s.get("lease_ttl") or 0) > visibility_timeout:
            found.append(
                Finding(
                    "PW023",
                    "warning",
                    f"idempotent_task lease of {s['lease_ttl']:g}s exceeds the visibility "
                    f"timeout of {visibility_timeout:g}s: a redelivery after a worker crash "
                    "finds the lease still held and is re-queued until it expires. Lower "
                    "lease_ttl below the visibility timeout.",
                )
            )
            continue
        if reason:
            found.append(
                Finding(
                    "PW023",
                    "warning",
                    f"{reason}; the broker redelivers a task that runs longer than "
                    f"{visibility_timeout:g}s. Use resilient_task(requeue_when_limited=True), "
                    "set a bulkhead timeout or lower max_time.",
                )
            )
    return tuple(found)
