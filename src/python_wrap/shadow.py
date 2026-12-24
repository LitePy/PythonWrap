"""Shadow traffic: run a candidate beside the primary and report differences.

`shadow_call` always returns the primary's result; the candidate runs in the background on
a sampled fraction of calls and can never delay, fail or alter the primary call.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from python_wrap import _core, _fork
from python_wrap.aio import _check_timeout

__all__ = ["ShadowDiff", "shadow_call"]


@dataclass(frozen=True)
class ShadowDiff:
    """Outcome of one shadowed call."""

    function: str
    primary_result: Any
    candidate_result: Any
    candidate_error: BaseException | None
    matched: bool
    primary_seconds: float
    candidate_seconds: float


def shadow_call(
    primary: Callable[..., Any],
    candidate: Callable[..., Any],
    *,
    sample: float = 1.0,
    timeout: float | None = None,
    compare: Callable[[Any, Any], bool] | None = None,
    on_diff: Callable[[ShadowDiff], None] | None = None,
    max_concurrent: int = 16,
) -> Callable[..., Any]:
    """Wrap ``primary`` so ``sample`` of calls also run ``candidate`` in the background.

    Works for ``def`` and ``async def`` pairs (use matching kinds). The wrapper returns
    ``primary(*a, **k)`` unchanged; candidate errors/timeouts are reported, never raised.
    ``on_diff`` receives every non-matching outcome (mismatch or candidate error). Calls
    beyond ``max_concurrent`` in-flight shadow runs are skipped. Events: ``shadow.matched``,
    ``shadow.mismatch``, ``shadow.error``. The sync wrapper has ``.wait(timeout=None)`` and the
    async one ``await .await_pending()`` to drain pending shadow runs (for tests/shutdown).

    Raises:
        ValueError: ``sample`` is outside [0, 1], ``max_concurrent`` < 1 or bad ``timeout``.
    """
    if not 0.0 <= sample <= 1.0:
        raise ValueError("sample must be between 0.0 and 1.0")
    if isinstance(max_concurrent, bool) or max_concurrent < 1:
        raise ValueError("max_concurrent must be an integer >= 1")
    _check_timeout(timeout, "timeout")
    name = getattr(primary, "__qualname__", repr(primary))
    same = compare or (lambda a, b: bool(a == b))
    lock = _fork.ForkSafeLock()
    threads: set[threading.Thread] = set()
    tasks: set[asyncio.Task[None]] = set()
    inflight = 0

    def report(p: Any, c: Any, err: BaseException | None, ps: float, cs: float) -> None:
        try:
            ok = err is None and same(p, c)
        except Exception as exc:  # a failing comparator is a candidate-side problem
            ok, err = False, exc
        diff = ShadowDiff(name, p, c, err, ok, ps, cs)
        if ok:
            _core.emit("shadow.matched", name, matched=True, error=None, seconds=cs)
        elif err is not None:
            _core.emit("shadow.error", name, matched=False, error=err, seconds=cs)
        else:
            _core.emit("shadow.mismatch", name, matched=False, error=None, seconds=cs)
        if not ok and on_diff is not None:
            try:
                on_diff(diff)
            except Exception:
                _core.get_logger().exception("shadow on_diff for %s failed", name)

    def admit() -> bool:
        nonlocal inflight
        if sample < 1.0 and random.random() >= sample:
            return False
        with lock:
            if inflight >= max_concurrent:
                return False
            inflight += 1
        return True

    def release() -> None:
        nonlocal inflight
        with lock:
            inflight -= 1

    if inspect.iscoroutinefunction(primary):

        @functools.wraps(primary)
        async def awrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = _core.monotonic()
            result = await primary(*args, **kwargs)
            ps = _core.monotonic() - t0
            if admit():

                async def run() -> None:
                    c0, cand, err = _core.monotonic(), None, None
                    try:
                        cand = await asyncio.wait_for(candidate(*args, **kwargs), timeout)
                    except BaseException as exc:  # incl. timeout; cancellation re-raised below
                        if isinstance(exc, asyncio.CancelledError):
                            release()
                            raise
                        err = exc
                    release()
                    report(result, cand, err, ps, _core.monotonic() - c0)

                task = asyncio.get_running_loop().create_task(run())
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            return result

        async def await_pending() -> None:
            while tasks:
                await asyncio.gather(*tuple(tasks), return_exceptions=True)

        awrapper.await_pending = await_pending  # type: ignore[attr-defined]
        return awrapper

    @functools.wraps(primary)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        t0 = _core.monotonic()
        result = primary(*args, **kwargs)
        ps = _core.monotonic() - t0
        if admit():

            def run() -> None:
                c0 = _core.monotonic()
                box: list[Any] = [None, None]  # [result, error]

                def call() -> None:
                    try:
                        box[0] = candidate(*args, **kwargs)
                    except BaseException as exc:
                        box[1] = exc

                # shortcut: a timed-out candidate thread is abandoned, not killed.
                inner = threading.Thread(target=call, daemon=True)
                inner.start()
                inner.join(timeout)
                if inner.is_alive():
                    box[1] = TimeoutError(f"shadow candidate exceeded {timeout}s")
                release()
                try:
                    report(result, box[0], box[1], ps, _core.monotonic() - c0)
                finally:
                    with lock:
                        threads.discard(threading.current_thread())

            th = threading.Thread(target=run, daemon=True)
            with lock:
                threads.add(th)
            th.start()
        return result

    def wait(timeout: float | None = None) -> bool:
        """Block until pending shadow runs finish; ``False`` if ``timeout`` elapsed first."""
        end = None if timeout is None else _core.monotonic() + timeout
        while True:
            with lock:
                pending = tuple(threads)
            if not pending:
                return True
            for th in pending:
                th.join(None if end is None else max(0.0, end - _core.monotonic()))
                if th.is_alive():
                    return False

    wrapper.wait = wait  # type: ignore[attr-defined]
    return wrapper
