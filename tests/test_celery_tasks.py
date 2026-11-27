"""resilient_task, idempotent_task and the hard-limit deadline for Celery tasks."""

from __future__ import annotations

import contextlib
import contextvars
import warnings
from types import SimpleNamespace
from typing import Any

import pytest

from python_wrap import _fork
from python_wrap import celery as pw_celery
from python_wrap.celery import (
    _header,
    check_visibility,
    idempotent_task,
    resilient_task,
)
from python_wrap.circuit import CircuitBreaker
from python_wrap.concurrency import RateLimiter
from python_wrap.coordination import AlreadyRunning
from python_wrap.errors import CircuitOpenError


class Requeued(Exception):
    pass


class Task:
    name = "demo.task"

    def __init__(self, task_id: str | None = None) -> None:
        self.request = SimpleNamespace(retries=0, id=task_id)
        self.countdown: float | None = None
        self.options: dict[str, Any] = {}

    def retry(self, **options: Any) -> Requeued:
        self.countdown = options["countdown"]
        self.options = options
        return Requeued()


def test_idempotent_task_runs_body_once_for_a_redelivery() -> None:
    runs: list[int] = []

    @idempotent_task(scope="arguments")
    def body(self: Task, n: int) -> int:
        runs.append(n)
        return n * 2

    task = Task()
    assert body(task, 3) == body(task, 3) == 6
    assert runs == [3]
    assert body(task, 4) == 8


def test_resilient_task_requeues_with_the_breakers_retry_after() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=42, name="g12-vendor")

    @resilient_task(breaker)
    def body(self: Task) -> None:
        raise ConnectionError

    task = Task()
    with pytest.raises(ConnectionError):
        body(task)  # opens the breaker; ConnectionError is not a requeue error
    with pytest.raises(Requeued):
        body(task)
    assert task.countdown is not None and 40 < task.countdown <= 42


def test_blocking_limiter_requeues_instead_of_sleeping() -> None:
    limiter = RateLimiter(1, 60, block=True)

    @resilient_task(limiter)
    def body(self: Task) -> int:
        return 1

    task = Task()
    assert body(task) == 1
    with pytest.raises(Requeued):
        body(task)
    assert task.countdown is not None and task.countdown > 50


def test_unbound_task_is_rejected() -> None:
    @resilient_task()
    def body(x: int) -> int:
        return x

    with pytest.raises(TypeError, match="bind=True"):
        body(1)


def test_visibility_check_flags_blocking_limiter() -> None:
    limiter = RateLimiter(1, 1, block=True)
    assert [f.code for f in check_visibility(limiter(lambda: 1), 300)] == ["PW023"]
    assert check_visibility(CircuitBreaker(name="g12-ok")(lambda: 1), 300) == ()


def test_error_type_is_circuit_open() -> None:
    assert issubclass(CircuitOpenError, Exception)


def test_header_read_from_request_headers_mapping() -> None:
    mapped = SimpleNamespace(headers={"x_request_id": "from-mapping"})
    assert _header(mapped, "x_request_id") == "from-mapping"
    assert _header(mapped, "x_deadline_at") is None
    attribute = SimpleNamespace(x_request_id="from-attribute", headers={"x_request_id": "other"})
    assert _header(attribute, "x_request_id") == "from-attribute"
    assert _header(SimpleNamespace(headers=None), "x_request_id") is None


def test_inherited_flag_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    bound: list[dict[str, Any]] = []

    def record(fields: dict[str, Any], budget: float | None = None) -> contextlib.ExitStack:
        bound.append(fields)
        return contextlib.ExitStack()

    monkeypatch.setattr(pw_celery, "scope", record)
    app = object()
    handle = object.__new__(pw_celery.TaskContext)
    handle.app, handle.use_soft_deadline = app, True
    handle.hard_margin, handle.inherit_deadline = 5.0, False
    handle.closed, handle._active = False, 0
    handle._lock = _fork.ForkSafeLock()
    handle._scopes = contextvars.ContextVar("g16_scopes", default=())

    inherited = SimpleNamespace(
        app=app,
        name="demo.task",
        soft_time_limit=None,
        request=SimpleNamespace(headers={"x_request_id": "req-16"}),
    )
    handle._before(task=inherited, task_id="t-1")
    fresh = SimpleNamespace(
        app=app, name="demo.task", soft_time_limit=None, request=SimpleNamespace(retries=0)
    )
    handle._before(task=fresh, task_id="t-2")

    assert bound[0]["request_id_inherited"] is True
    assert bound[0]["request_id"] == "req-16"
    assert bound[1]["request_id_inherited"] is False
    assert "request_id" not in bound[1]


def test_delivery_scope_runs_each_distinct_task_id() -> None:
    runs: list[int] = []

    @idempotent_task(scope="delivery")
    def body(self: Task, n: int) -> int:
        runs.append(n)
        return n

    body(Task("g15-distinct-1"), 7)
    body(Task("g15-distinct-2"), 7)
    assert runs == [7, 7]


def test_delivery_scope_runs_once_for_a_redelivery() -> None:
    runs: list[int] = []

    @idempotent_task(scope="delivery")
    def body(self: Task, n: int) -> int:
        runs.append(n)
        return n * 2

    first, again = Task("g15-redeliver"), Task("g15-redeliver")
    assert body(first, 3) == body(again, 3) == 6
    assert runs == [3]


def test_arguments_scope_keeps_old_behaviour() -> None:
    runs: list[int] = []

    @idempotent_task(scope="arguments")
    def body(self: Task, n: int) -> int:
        runs.append(n)
        return n

    body(Task("g15-args-1"), 9)
    body(Task("g15-args-2"), 9)
    assert runs == [9]


def test_default_scope_warns_in_0_4(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pw_celery, "_DEFAULT_SCOPE_WARNED", False)
    with pytest.warns(FutureWarning, match="0.5.0"):
        idempotent_task()(lambda self: 1)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        idempotent_task()(lambda self: 1)
    assert not [w for w in seen if issubclass(w.category, FutureWarning)]


def test_key_overrides_scope_without_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        @idempotent_task(key="g15-fixed", scope="delivery")
        def body(self: Task) -> str:
            return "ran"

    assert body(Task("g15-key-a")) == "ran"
    assert body(Task("g15-key-b")) == "ran"  # the stored result under the fixed key


def test_requeue_while_running_does_not_consume_retries() -> None:
    @idempotent_task(scope="delivery", requeue_delay=30)
    def body(self: Task) -> str:
        with pytest.raises(Requeued):
            outer_call(self)  # same id: finds the lease held by this run
        return "done"

    outer_call = body
    task = Task("g15-requeue")
    task.request.retries = 2
    assert body(task) == "done"
    # The nested delivery was re-queued (not raised) with the task's own limit kept open.
    assert task.options["max_retries"] == 3
    assert task.options["headers"] == {"x_pw_requeues": 1}
    assert 30 <= task.countdown <= 45


def test_requeue_limit_then_already_running() -> None:
    attempts: list[str] = []

    @idempotent_task(scope="delivery", requeue_limit=2)
    def body(self: Task) -> str:
        for count in range(3):
            self.request.x_pw_requeues = count
            try:
                body_inner(self)
                attempts.append("ran")
            except AlreadyRunning:
                attempts.append("already-running")
            except Requeued:
                attempts.append("requeued")
        return "done"

    body_inner = body
    task = Task("g15-limit")
    assert body(task) == "done"
    assert attempts == ["requeued", "requeued", "already-running"]


def test_missing_task_id_raises_with_hint() -> None:
    @idempotent_task(scope="delivery")
    def body(self: Task) -> int:
        return 1

    with pytest.raises(TypeError, match="key="):
        body(Task(None))


def test_pw023_lease_longer_than_visibility() -> None:
    @idempotent_task(scope="delivery", lease_ttl=600)
    def body(self: Task) -> int:
        return 1

    found = check_visibility(body, 300)
    assert [f.code for f in found] == ["PW023"]
    assert "lease" in found[0].message

    @idempotent_task(scope="delivery", lease_ttl=60)
    def short(self: Task) -> int:
        return 1

    assert check_visibility(short, 300) == ()
