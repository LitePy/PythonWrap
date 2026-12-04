"""Context propagation from a publisher to a real Celery worker.

Runs an embedded worker thread (``celery.contrib.testing.worker.start_worker``, solo pool)
against an in-memory broker and result backend, so headers travel through the real
message path. With PW_CELERY_REDIS_URL set, also checks redelivery after a prefork crash.
"""

from __future__ import annotations

import pytest

celery = pytest.importorskip("celery", reason="needs the celery package")
pytest.importorskip(
    "celery.contrib.testing.worker", reason="celery.contrib.testing is not in this version"
)

from celery.contrib.testing.worker import start_worker  # noqa: E402

from python_wrap.celery import _header, install  # noqa: E402
from python_wrap.deadline import deadline, remaining  # noqa: E402
from python_wrap.logs import current_log_context, log_context  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_logging():
    # Embedded workers reconfigure the root logger; put it back so later tests' log
    # capture (caplog) keeps working.
    import logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def app():
    app = celery.Celery(
        "pythonwrap-real-worker",
        broker="memory://",
        backend="cache+memory://",
    )
    app.conf.update(
        task_always_eager=False,
        worker_hijack_root_logger=False,
        task_store_eager_result=True,
    )

    @app.task(name="pw.real.report", bind=True, shared=False)
    def report(self):
        return {
            "log": current_log_context(),
            "remaining": remaining(),
            "header_request_id": _header(self.request, "x_request_id"),
        }

    app.finalize()
    yield app
    app.close()


def _run(app, publish):
    """Publish via ``publish()`` and wait for the result from an embedded worker."""
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=20):
        result = publish()
        return result.get(timeout=20)


def test_request_id_reaches_the_task(app):
    handle = install(app)
    try:
        with log_context(request_id="req-real-1"):
            data = _run(app, lambda: app.tasks["pw.real.report"].delay())
    finally:
        handle.close()
    assert data["log"]["request_id"] == "req-real-1"
    assert data["log"]["request_id_inherited"] is True
    assert data["header_request_id"] == "req-real-1"


def test_inherited_deadline_shortens_the_task_budget(app):
    handle = install(app, inherit_deadline=True)
    try:
        with log_context(request_id="req-real-2"), deadline(5.0):
            published_left = remaining()
            data = _run(app, lambda: app.tasks["pw.real.report"].delay())
    finally:
        handle.close()
    assert data["remaining"] is not None
    assert data["remaining"] <= published_left + 1e-6
    assert data["remaining"] > 0


def test_no_deadline_inherited_by_default(app):
    handle = install(app)
    try:
        with log_context(request_id="req-real-3"), deadline(5.0):
            data = _run(app, lambda: app.tasks["pw.real.report"].delay())
    finally:
        handle.close()
    assert data["log"]["request_id"] == "req-real-3"
    assert data["remaining"] is None


def test_explicit_header_is_not_overwritten(app):
    handle = install(app)
    try:
        with log_context(request_id="req-outer"):
            data = _run(
                app,
                lambda: app.tasks["pw.real.report"].apply_async(
                    headers={"x_request_id": "explicit-id"}
                ),
            )
    finally:
        handle.close()
    assert data["header_request_id"] == "explicit-id"
    assert data["log"]["request_id"] == "explicit-id"


def test_task_delivered_twice_runs_once_with_delivery_scope(app):
    from python_wrap.celery import idempotent_task

    runs: list[int] = []

    @app.task(name="pw.real.once", bind=True, shared=False)
    @idempotent_task(scope="delivery", ttl="10m")
    def once(self, n):
        runs.append(n)
        return n * 10

    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=20):
        first = app.tasks["pw.real.once"].apply_async((4,), task_id="g15-real-same-id")
        again = app.tasks["pw.real.once"].apply_async((4,), task_id="g15-real-same-id")
        assert first.get(timeout=20) == again.get(timeout=20) == 40
    assert runs == [4]


def test_waiting_delivery_preserves_task_retry_allowance(app):
    import threading

    from celery.signals import task_retry

    from python_wrap.celery import idempotent_task
    from python_wrap.coordination import Lease, LocalLease

    backend = LocalLease()
    retried = threading.Event()
    attempts = []

    @app.task(name="pw.real.wait", bind=True, shared=False, max_retries=1)
    @idempotent_task(scope="delivery", backend=backend, requeue_delay=0.2, requeue_limit=10)
    def work(self):
        attempts.append(self.request.retries)
        if self.request.retries == 0:
            raise self.retry(countdown=0, exc=TimeoutError("transient"))
        return "done"

    def on_retry(sender, request, **_):
        if getattr(sender, "name", None) == "pw.real.wait" and request.retries == 0:
            retried.set()

    task_retry.connect(on_retry, weak=False)
    try:
        with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=20):
            with Lease("idem:celery:pw.real.wait:id:waiting", backend=backend, ttl=20):
                result = work.apply_async(task_id="waiting")
                assert retried.wait(10)
            assert result.get(timeout=20) == "done"
    finally:
        task_retry.disconnect(on_retry)
    assert attempts == [0, 1]


def _crash_worker_app(url, namespace):
    import json
    import os

    import redis

    from python_wrap import RedisStore
    from python_wrap.celery import idempotent_task

    client = redis.Redis.from_url(url)
    attempts = f"{namespace}:attempts"
    worker_app = celery.Celery(namespace, broker=url, backend=url)
    worker_app.conf.update(
        task_default_queue=namespace,
        worker_hijack_root_logger=False,
        worker_lost_wait=0.5,
    )

    @worker_app.task(
        name=f"{namespace}.work",
        bind=True,
        shared=False,
        acks_late=True,
        reject_on_worker_lost=True,
    )
    @idempotent_task(
        scope="delivery",
        store=RedisStore(
            client,
            f"{namespace}:results:",
            dumps=json.dumps,
            loads=json.loads,
            on_backend_error="raise",
        ),
        lease_ttl=2,
        requeue_delay=0.2,
        requeue_limit=20,
    )
    def work(self):
        if client.incr(attempts) == 1:
            os._exit(17)
        return {"attempts": int(client.get(attempts)), "retries": self.request.retries}

    return worker_app, client


def test_worker_loss_redelivers_after_lease_expiration(tmp_path):
    import os
    import subprocess
    import sys
    import uuid
    from pathlib import Path

    url = os.environ.get("PW_CELERY_REDIS_URL")
    if not url:
        pytest.skip("set PW_CELERY_REDIS_URL to exercise Redis broker redelivery")
    pytest.importorskip("redis")
    namespace = f"pw-test:{uuid.uuid4().hex}"
    app, client = _crash_worker_app(url, namespace)
    log = tmp_path / "worker.log"
    with log.open("w") as output:
        worker = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import os, sys, billiard; billiard.set_start_method('fork', force=True); "
                    "from test_celery_real_worker import _crash_worker_app; "
                    "app, _ = _crash_worker_app(os.environ['PW_CELERY_REDIS_URL'], sys.argv[1]); "
                    "app.worker_main(['worker', '--pool=prefork', '--concurrency=1', "
                    "'--without-gossip', '--without-mingle', '--without-heartbeat'])"
                ),
                namespace,
            ],
            cwd=Path(__file__).parent,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            result = app.tasks[f"{namespace}.work"].delay()
            assert result.get(timeout=40) == {"attempts": 2, "retries": 0}
        except Exception as exc:
            pytest.fail(f"{exc!r}\n{log.read_text()}")
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
            keys = list(client.scan_iter(match=f"{namespace}:*"))
            if keys:
                client.delete(*keys)
            app.close()
            client.close()
