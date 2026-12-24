"""Resilience for generators and streams.

* `iter_timeout` — bound the time to the first item, between items and overall, for a sync
  or async iterable (directly or as a decorator on generator functions).
* `retry_iter` — restart a generator function that fails, by default only while it has not
  yielded anything yet (so no item is ever duplicated).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import inspect
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Iterator
from typing import Any, TypeVar, overload

from python_wrap import _core
from python_wrap.aio import _check_timeout
from python_wrap.deadline import remaining
from python_wrap.errors import PythonWrapError, TimeoutExpired
from python_wrap.retry import _compute_delay, _validate

__all__ = ["apaginate", "iter_timeout", "paginate", "retry_iter"]

T = TypeVar("T")
ExceptionTypes = type[BaseException] | tuple[type[BaseException], ...]
_DONE = object()


class _Budget:
    """Works out how long the next item may take and which limit that comes from."""

    def __init__(self, first_item: float | None, item_gap: float | None, total: float | None):
        for name, value in (("first_item", first_item), ("item_gap", item_gap), ("total", total)):
            _check_timeout(value, name)
        self.first_item, self.item_gap, self.total = first_item, item_gap, total
        self.start = _core.monotonic()
        self.first = True

    def next_wait(self) -> tuple[float | None, float]:
        """``(seconds to wait or None for unlimited, seconds configured for that limit)``."""
        now = _core.monotonic()
        per_item = self.first_item if self.first else self.item_gap
        self.first = False
        limits: list[tuple[float, float]] = []  # (wait, configured)
        if per_item is not None:
            limits.append((per_item, per_item))
        if self.total is not None:
            limits.append((self.start + self.total - now, self.total))
        left = remaining()
        if left is not None:
            limits.append((left, left))
        if not limits:
            return None, 0.0
        wait, configured = min(limits, key=lambda x: x[0])
        if wait <= 0:
            raise TimeoutExpired(f"iteration exceeded its {configured}s limit", seconds=configured)
        return wait, configured


def _expired(configured: float) -> TimeoutExpired:
    return TimeoutExpired(f"no item within {configured}s", seconds=configured)


def _sync_timeout(source: Iterable[T], budget: _Budget) -> Iterator[T]:
    it = iter(source)
    # shortcut: one worker thread per iteration; a stuck next() cannot be interrupted and
    # its thread lives until that call returns.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut: concurrent.futures.Future[Any] | None = None
    try:
        while True:
            wait, configured = budget.next_wait()
            fut = pool.submit(next, it, _DONE)
            try:
                item = fut.result(timeout=wait)
            except concurrent.futures.TimeoutError:
                if fut.cancel() or not fut.done():
                    raise _expired(configured) from None
                raise  # pragma: no cover - the call itself raised TimeoutError
            fut = None
            if item is _DONE:
                return
            yield item
    finally:
        close = getattr(it, "close", None)
        if close is not None:
            if fut is not None and not fut.done():
                # still running in the worker: close once it returns
                fut.add_done_callback(lambda _f: close())
            else:
                close()
        pool.shutdown(wait=False)


async def _async_timeout(
    source: AsyncIterable[T] | Iterable[T], budget: _Budget
) -> AsyncIterator[T]:
    it = source.__aiter__() if isinstance(source, AsyncIterable) else _aiter_sync(source)
    try:
        while True:
            wait, configured = budget.next_wait()
            try:
                item = await asyncio.wait_for(it.__anext__(), wait)
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                raise _expired(configured) from None
            yield item
    finally:
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            await aclose()


async def _aiter_sync(source: Iterable[T]) -> AsyncIterator[T]:
    for item in source:
        yield item


def _wrap(source: Any, budget_args: tuple[float | None, float | None, float | None]) -> Any:
    budget = _Budget(*budget_args)
    if isinstance(source, AsyncIterable):
        return _async_timeout(source, budget)
    return _sync_timeout(source, budget)


@overload
def iter_timeout(
    source: AsyncIterable[T],
    /,
    *,
    first_item: float | None = ...,
    item_gap: float | None = ...,
    total: float | None = ...,
) -> AsyncIterator[T]: ...
@overload
def iter_timeout(
    source: Iterable[T],
    /,
    *,
    first_item: float | None = ...,
    item_gap: float | None = ...,
    total: float | None = ...,
) -> Iterator[T]: ...
@overload
def iter_timeout(
    source: None = ...,
    /,
    *,
    first_item: float | None = ...,
    item_gap: float | None = ...,
    total: float | None = ...,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]: ...
@overload
def iter_timeout(
    source: Callable[..., Any],
    /,
    *,
    first_item: float | None = ...,
    item_gap: float | None = ...,
    total: float | None = ...,
) -> Callable[..., Any]: ...
def iter_timeout(
    source: Any = None,
    /,
    *,
    first_item: float | None = None,
    item_gap: float | None = None,
    total: float | None = None,
) -> Any:
    """Raise `TimeoutExpired` when a stream is too slow, and close it cleanly.

    Use it on an iterable (sync or async) or as a decorator on a generator function.
    The limits are ``first_item`` (until the first item), ``item_gap`` (between
    consecutive items) and ``total`` (whole iteration); an active `deadline` also
    applies. On timeout or early exit the underlying iterator is closed (``close()`` /
    ``aclose()``). Sync iterators are advanced in a worker thread, so a blocked ``next()``
    cannot be interrupted, only abandoned.

    Raises:
        ValueError: A limit is not ``None`` or a finite number > 0.
        TimeoutExpired: A limit was exceeded.
    """
    args = (first_item, item_gap, total)
    _Budget(*args)  # validate eagerly
    if source is None:
        return lambda f: iter_timeout(f, first_item=first_item, item_gap=item_gap, total=total)
    if isinstance(source, (Iterable, AsyncIterable)):
        return _wrap(source, args)
    if not callable(source):
        raise TypeError(f"iter_timeout() needs an iterable or a generator function, got {source!r}")
    func = source

    @functools.wraps(func)
    def wrapper(*a: Any, **k: Any) -> Any:
        return _wrap(func(*a, **k), args)

    return wrapper


def _decorate_retry(
    func: Callable[..., Any],
    max_attempts: int,
    delay: float,
    backoff: float,
    max_delay: float | None,
    jitter: float | str,
    on: ExceptionTypes,
    retry_if: Callable[[BaseException], bool] | None,
    before_first_only: bool,
) -> Callable[..., Any]:
    def should_retry(exc: BaseException, attempt: int, yielded: bool) -> bool:
        if before_first_only and yielded:
            return False
        cap = _core.overrides.max_attempts
        if attempt >= (max_attempts if cap is None else min(max_attempts, cap)):
            return False
        return retry_if is None or retry_if(exc)

    def pause(attempt: int) -> float:
        return _compute_delay(attempt, delay, backoff, max_delay, jitter)

    if inspect.isasyncgenfunction(func):

        @functools.wraps(func)
        async def agen(*a: Any, **k: Any) -> AsyncIterator[Any]:
            attempt = 0
            while True:
                attempt += 1
                yielded = False
                gen = func(*a, **k)
                try:
                    async for item in gen:
                        yielded = True
                        yield item
                    return
                except GeneratorExit:
                    raise
                except on as exc:
                    if not should_retry(exc, attempt, yielded):
                        raise
                finally:
                    await gen.aclose()
                await _core.async_sleep(pause(attempt))

        return agen

    if not inspect.isgeneratorfunction(func):
        raise TypeError("retry_iter() needs a generator or async generator function")

    @functools.wraps(func)
    def gen_wrapper(*a: Any, **k: Any) -> Iterator[Any]:
        attempt = 0
        while True:
            attempt += 1
            yielded = False
            gen = func(*a, **k)
            try:
                for item in gen:
                    yielded = True
                    yield item
                return
            except GeneratorExit:
                raise
            except on as exc:
                if not should_retry(exc, attempt, yielded):
                    raise
            finally:
                gen.close()
            _core.sleep(pause(attempt))

    return gen_wrapper


def retry_iter(
    func: Callable[..., Any] | None = None,
    /,
    *,
    max_attempts: int = 3,
    delay: float = 0.5,
    backoff: float = 2.0,
    max_delay: float | None = 30.0,
    jitter: float | str = "equal",
    on: ExceptionTypes = Exception,
    retry_if: Callable[[BaseException], bool] | None = None,
    before_first_only: bool = True,
) -> Any:
    """Restart a (async) generator function when it fails.

    With ``before_first_only`` (default) only failures before the first yielded item are
    retried; afterwards errors propagate, so no item is duplicated. With ``False`` the
    generator restarts from scratch even mid-stream (items may repeat). Waits go through
    the toolkit's sleep, so `fast_mode()` and `fake_clock()` apply.

    Raises:
        ValueError: Invalid ``max_attempts``/``delay``/``backoff``/``max_delay``/``jitter``.
        TypeError: ``func`` is not a generator or async generator function.
    """
    _validate(max_attempts, delay, backoff, max_delay, jitter)

    def decorate(f: Callable[..., Any]) -> Callable[..., Any]:
        return _decorate_retry(
            f, max_attempts, delay, backoff, max_delay, jitter, on, retry_if, before_first_only
        )

    return decorate if func is None else decorate(func)


def _check_pages(max_pages: int | None) -> None:
    if max_pages is not None and (isinstance(max_pages, bool) or max_pages < 1):
        raise ValueError("max_pages must be None or an integer >= 1")


def _seen_before(seen: set[Any], cursor: Any, detect: bool) -> None:
    if not detect:
        return
    try:
        if cursor in seen:
            raise PythonWrapError(f"pagination cursor repeated: {cursor!r}")
        seen.add(cursor)
    except TypeError:
        pass  # shortcut: unhashable cursors are not cycle-checked; use hashable cursors


def _pages(
    fetch_page: Callable[[Any], Any],
    next_cursor: Callable[[Any], Any],
    initial_cursor: Any,
    max_pages: int | None,
    detect: bool,
) -> Iterator[Any]:
    cursor, seen, count = initial_cursor, set[Any](), 0
    _seen_before(seen, cursor, detect)
    while True:
        page = fetch_page(cursor)
        count += 1
        yield page
        cursor = next_cursor(page)
        if cursor is None or (max_pages is not None and count >= max_pages):
            return
        _seen_before(seen, cursor, detect)


async def _apages(
    fetch_page: Callable[[Any], Any],
    next_cursor: Callable[[Any], Any],
    initial_cursor: Any,
    max_pages: int | None,
    detect: bool,
) -> AsyncIterator[Any]:
    cursor, seen, count = initial_cursor, set[Any](), 0
    _seen_before(seen, cursor, detect)
    while True:
        page = await fetch_page(cursor)
        count += 1
        yield page
        cursor = next_cursor(page)
        if cursor is None or (max_pages is not None and count >= max_pages):
            return
        _seen_before(seen, cursor, detect)


def paginate(
    fetch_page: Callable[[Any], Any],
    *,
    next_cursor: Callable[[Any], Any],
    items: Callable[[Any], Iterable[Any]] | None = None,
    initial_cursor: Any = None,
    max_pages: int | None = None,
    page_timeout: float | None = None,
    total_timeout: float | None = None,
    detect_cycles: bool = True,
) -> Iterator[Any]:
    """Lazily walk a cursor-paginated API, yielding items (or whole pages if ``items`` is None).

    ``fetch_page(cursor)`` is called with ``initial_cursor`` first, then with each
    ``next_cursor(page)`` until that is ``None`` or ``max_pages`` pages were fetched. Decorate
    ``fetch_page`` with `retry` / `rate_limit` / `policy` for per-page resilience.
    ``page_timeout`` bounds each page fetch, ``total_timeout`` the whole walk (see `iter_timeout`).

    Raises:
        PythonWrapError: A cursor repeats and ``detect_cycles`` is true.
        TimeoutExpired: A timeout was exceeded.
        ValueError: ``max_pages`` or a timeout is invalid.
    """
    _check_pages(max_pages)
    pages: Iterable[Any] = _pages(fetch_page, next_cursor, initial_cursor, max_pages, detect_cycles)
    if page_timeout is not None or total_timeout is not None:
        pages = iter_timeout(
            pages, first_item=page_timeout, item_gap=page_timeout, total=total_timeout
        )
    if items is None:
        return iter(pages)
    return (item for page in pages for item in items(page))


async def apaginate(
    fetch_page: Callable[[Any], Any],
    *,
    next_cursor: Callable[[Any], Any],
    items: Callable[[Any], Iterable[Any]] | None = None,
    initial_cursor: Any = None,
    max_pages: int | None = None,
    page_timeout: float | None = None,
    total_timeout: float | None = None,
    detect_cycles: bool = True,
) -> AsyncIterator[Any]:
    """Async counterpart of `paginate`; ``fetch_page`` is an async callable."""
    _check_pages(max_pages)
    pages: AsyncIterable[Any] = _apages(
        fetch_page, next_cursor, initial_cursor, max_pages, detect_cycles
    )
    if page_timeout is not None or total_timeout is not None:
        pages = iter_timeout(
            pages, first_item=page_timeout, item_gap=page_timeout, total=total_timeout
        )
    async for page in pages:
        if items is None:
            yield page
        else:
            for item in items(page):
                yield item
