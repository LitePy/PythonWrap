"""Run fork regressions in a disposable interpreter so hangs cannot wedge pytest."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

posix_only = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")


@posix_only
def test_fork_resets_inherited_locks_cache_flights_and_periodic():
    script = """
import os, threading, logging
from python_wrap import memoize, once, singleflight, periodic, RateLimiter, Bulkhead, CircuitBreaker
from python_wrap._fork import ForkSafeLock, ForkSafeRLock
locks = [ForkSafeLock(), ForkSafeRLock()]
ready, finish = threading.Event(), threading.Event()
def holder():
    with locks[0], locks[1]:
        ready.set(); finish.wait(5)
thread = threading.Thread(target=holder); thread.start(); assert ready.wait(2)
calls = []
@memoize
def cached(): calls.append(1); return len(calls)
assert cached() == 1
limiter = RateLimiter(1, 60)
assert limiter.try_acquire()
@periodic(60)
def background(): pass
background.start()
bulkhead = Bulkhead(1, timeout=0)
bulkhead.acquire()
breaker = CircuitBreaker()
breaker.force_open()
parent = os.getpid()
started, release = threading.Event(), threading.Event()
@singleflight
def flight():
    if os.getpid() == parent:
        started.set(); release.wait(5)
    return os.getpid()
leader = threading.Thread(target=flight); leader.start(); assert started.wait(2)
pid = os.fork()
if pid == 0:
    try:
        for lock in locks:
            assert lock.acquire(False); lock.release()
        assert cached() == 2
        assert limiter.try_acquire()
        assert flight() == os.getpid()
        bulkhead.acquire(); bulkhead.release()
        assert breaker.state.value == 'closed'
        assert not background.running
        assert background.stop()
    except BaseException:
        import traceback; traceback.print_exc(); os._exit(1)
    os._exit(0)
_, status = os.waitpid(pid, 0)
finish.set(); release.set(); thread.join(); leader.join(); background.stop(); bulkhead.release()
assert os.waitstatus_to_exitcode(status) == 0
assert cached() == 1 and not limiter.try_acquire()
"""
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)], capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_fork_registry_does_not_retain_decorators():
    import gc
    import weakref

    from python_wrap import memoize
    from python_wrap._fork import ForkSafeLock

    lock = ForkSafeLock()
    ref = weakref.ref(lock)
    del lock
    gc.collect()
    assert ref() is None

    def create():
        @memoize
        def work():
            return 1

        return weakref.ref(work)

    ref = create()
    gc.collect()
    assert ref() is None


def _child_exit(ok: bool) -> None:
    os._exit(0 if ok else 1)


def _wait_exit(pid: int) -> int:
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


@posix_only
def test_watch_polls_in_forked_child(tmp_path: Path):
    from python_wrap.policies import FileSource, PolicyRegistry

    path = tmp_path / "policies.json"
    path.write_text(json.dumps({"db": {"retry": {"max_attempts": 1, "delay": 0}}}))
    registry = PolicyRegistry()
    watch = registry.watch(FileSource(path), interval=0.05)
    watch_thread_alive = watch.alive
    path.write_text(json.dumps({"db": {"retry": {"max_attempts": 3, "delay": 0}}}))
    pid = os.fork()
    if pid == 0:
        ok = False
        try:
            # Resolving a policy is what starts the child's own poll thread.
            registry.resilient("db")(lambda: None)()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if registry._versions.get("db", 0) >= 2 and watch.alive:
                    ok = True
                    break
                time.sleep(0.02)
        finally:
            _child_exit(ok)
    try:
        assert watch_thread_alive
        assert _wait_exit(pid) == 0
    finally:
        watch.stop()


@posix_only
def test_watch_alive_false_in_child_until_first_use(tmp_path: Path):
    from python_wrap.policies import FileSource, PolicyRegistry

    path = tmp_path / "policies.json"
    path.write_text(json.dumps({"db": {"retry": {"max_attempts": 1, "delay": 0}}}))
    registry = PolicyRegistry()
    watch = registry.watch(FileSource(path), interval=0.05)
    assert watch.alive
    pid = os.fork()
    if pid == 0:
        ok = False
        try:
            before = not watch.alive
            registry.resilient("db")(lambda: None)()
            ok = before and watch.alive and watch.pid == os.getpid()
        finally:
            _child_exit(ok)
    try:
        assert _wait_exit(pid) == 0
        assert watch.alive
    finally:
        watch.stop()


class _FakeResult:
    def __init__(self, value: object) -> None:
        self.value = value

    def scalar(self) -> object:
        return self.value


class _FakeConnection:
    def __init__(self) -> None:
        self.closed = False
        self.invalidated = False

    def exec_driver_sql(self, sql: str, params: tuple = ()) -> _FakeResult:
        if "pg_advisory_unlock" in sql or "pg_try_advisory_lock" in sql:
            return _FakeResult(True)
        return _FakeResult(1)

    def invalidate(self) -> None:
        self.invalidated = True

    def close(self) -> None:
        self.closed = True


class _FakeEngine:
    """Stand-in engine: records dispose calls, hands out fake connections."""

    def __init__(self) -> None:
        self.disposed: list[bool] = []

    def connect(self) -> _FakeConnection:
        return _FakeConnection()

    def dispose(self, close: bool = True) -> None:
        self.disposed.append(close)


class _NoDisposeEngine(_FakeEngine):
    dispose = None  # type: ignore[assignment]


@posix_only
def test_sql_lock_backend_rebinds_after_fork():
    from python_wrap.coordination import PgAdvisoryLock

    engine = _FakeEngine()
    backend = PgAdvisoryLock(engine)
    assert backend.acquire("parent-key", "parent-token", 30)
    pid = os.fork()
    if pid == 0:
        ok = False
        try:
            # The parent's lease is not ours; its connection must not be reused.
            stale_release = backend.release("parent-key", "parent-token") is False
            acquired = backend.acquire("child-key", "child-token", 30)
            released = backend.release("child-key", "child-token")
            disposed_without_close = engine.disposed == [False]
            no_dispose = PgAdvisoryLock(_NoDisposeEngine())
            no_dispose._pid = -1  # simulate a backend created before a fork
            try:
                no_dispose.acquire("k", "t", 30)
                raises = False
            except RuntimeError:
                raises = True
            ok = stale_release and acquired and released and disposed_without_close and raises
        finally:
            _child_exit(ok)
    try:
        assert _wait_exit(pid) == 0
        assert backend.release("parent-key", "parent-token") is True
    finally:
        backend._connections.clear()


@posix_only
def test_http_policy_lock_usable_after_fork_with_lock_held():
    from python_wrap.http import HttpPolicy

    policy = HttpPolicy()
    held, finish = threading.Event(), threading.Event()

    def holder() -> None:
        with policy._lock:
            held.set()
            finish.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(2)
        pid = os.fork()
        if pid == 0:
            ok = False
            try:
                ok = policy._lock.acquire(False)
                if ok:
                    policy._lock.release()
            finally:
                _child_exit(ok)
        assert _wait_exit(pid) == 0
    finally:
        finish.set()
        thread.join()


# Plain threading locks that remain on purpose, keyed by (file, assignment target) with the
# allowed count and a one-line reason. Empty: every lock in the package is a _fork wrapper.
PLAIN_LOCK_ALLOW_LIST: dict[tuple[str, str], tuple[int, str]] = {}


def _plain_lock_sites() -> dict[tuple[str, str], int]:
    root = Path(__file__).resolve().parents[1] / "src" / "python_wrap"
    found: dict[tuple[str, str], int] = {}
    for path in sorted(root.rglob("*.py")):
        if path.name == "_fork.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        parents: dict[int, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[id(child)] = node
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Attribute)
                and node.attr in {"Lock", "RLock", "Condition"}
                and isinstance(node.value, ast.Name)
                and node.value.id == "threading"
            ):
                continue
            if node.attr == "Condition":
                # A Condition is only plain when it makes its own RLock (no argument).
                call = parents.get(id(node))
                if not (isinstance(call, ast.Call) and call.func is node and not call.args):
                    continue
            target = node
            while id(target) in parents and not isinstance(
                parents[id(target)], (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.stmt)
            ):
                target = parents[id(target)]
            owner = parents.get(id(target))
            if isinstance(owner, ast.Assign):
                name = ast.unparse(owner.targets[0])
            elif isinstance(owner, ast.AnnAssign):
                name = ast.unparse(owner.target)
            else:
                name = ast.unparse(target)
            key = (str(path.relative_to(root)), name)
            found[key] = found.get(key, 0) + 1
    return found


def test_condition_over_fork_safe_rlock_waits_and_notifies():
    import threading

    from python_wrap._fork import ForkSafeRLock

    cond = threading.Condition(ForkSafeRLock())
    with cond:
        assert cond.wait(0.01) is False
        cond.notify_all()


def test_no_plain_threading_locks_in_package():
    unexpected = []
    for key, count in _plain_lock_sites().items():
        allowed, _reason = PLAIN_LOCK_ALLOW_LIST.get(key, (0, ""))
        if count > allowed:
            unexpected.append(f"{key[0]}: {key[1]} ({count} plain, {allowed} allowed)")
    assert not unexpected, "use _fork.ForkSafeLock/ForkSafeRLock: " + "; ".join(unexpected)


class _AlwaysHeldStore:
    def acquire(self, key, token, ttl, limit=1):
        return True

    def renew(self, key, token, ttl):
        return True

    def release(self, key, token):
        return True


@posix_only
def test_renewer_restarts_after_fork():
    from python_wrap import Lease, coordination

    parent_lease = Lease("parent-held", backend=_AlwaysHeldStore(), ttl=60)
    with parent_lease:
        assert coordination._RENEWER._heap  # the parent's lease is queued for renewal
        pid = os.fork()
        if pid == 0:
            ok = False
            try:
                renewer = coordination._RENEWER
                # The child starts with no inherited heap entries and no renewal thread.
                ok = not renewer._heap and renewer._thread is None
                child_lease = Lease("child", backend=_AlwaysHeldStore(), ttl=0.3)
                with child_lease:
                    time.sleep(0.5)  # longer than the TTL: the child's own renewer runs
                    ok = ok and not child_lease.lost and renewer._thread is not None
                # Only the child's own (now finished) lease may remain queued.
                ok = ok and all(entry[2] is child_lease for entry in renewer._heap)
            finally:
                _child_exit(ok)
        assert _wait_exit(pid) == 0
