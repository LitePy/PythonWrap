"""gRPC integration: status classification plus duck-typed client and server interceptors.

Provisional: may change in a minor release.

Nothing here imports ``grpc``, so ``python_wrap`` keeps zero runtime dependencies. The
interceptors match grpcio's interceptor shapes (sync and ``grpc.aio``) for unary-unary
calls only; pass them to ``grpc.intercept_channel`` / ``grpc.server(interceptors=...)``
(or the ``aio`` equivalents).

Safe retry: with ``idempotent_methods=None`` every unary call is retried on a retryable
status; pass a collection of full method names (``"/pkg.Service/Method"``) to retry only
those.
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from python_wrap import propagation
from python_wrap.bulkhead import Bulkhead
from python_wrap.circuit import CircuitBreaker
from python_wrap.deadline import remaining
from python_wrap.errors import BulkheadFull
from python_wrap.retry import _compute_delay

__all__ = [
    "RETRYABLE_STATUS_CODES",
    "AsyncGrpcClientInterceptor",
    "AsyncGrpcServerInterceptor",
    "GrpcClientInterceptor",
    "GrpcServerInterceptor",
    "grpc_status_code",
    "grpc_transient",
]

RETRYABLE_STATUS_CODES: frozenset[str] = frozenset(
    {"UNAVAILABLE", "DEADLINE_EXCEEDED", "RESOURCE_EXHAUSTED", "ABORTED"}
)


def _name(code: Any) -> str | None:
    if code is None:
        return None
    name = getattr(code, "name", None)
    return name if isinstance(name, str) else str(code).rpartition(".")[2]


def grpc_status_code(exc: BaseException) -> str | None:
    """The status name (``"UNAVAILABLE"``...) of an ``RpcError``-shaped object, or `None`."""
    fn = getattr(exc, "code", None)
    if not callable(fn):
        return None
    try:
        code = fn()
    except Exception:
        return None
    return None if inspect.isawaitable(code) else _name(code)


def grpc_transient(exc: BaseException, *, codes: Iterable[str] = RETRYABLE_STATUS_CODES) -> bool:
    """True if ``exc`` carries one of the retryable status ``codes``."""
    code = grpc_status_code(exc)
    return code is not None and code in frozenset(codes)


def _replace(obj: Any, **changes: Any) -> Any:
    """``obj._replace`` (grpc's namedtuples) or a shallow copy with attributes set."""
    if hasattr(obj, "_replace"):
        return obj._replace(**changes)
    clone = copy.copy(obj)
    for key, value in changes.items():
        setattr(clone, key, value)
    return clone


class _Transient(Exception):
    """A retryable failure: either a raised error (``exc``) or a failed call (``res``)."""

    def __init__(self, res: Any, exc: BaseException | None) -> None:
        super().__init__("transient gRPC failure")
        self.res = res
        self.exc = exc


class _Out:
    __slots__ = ("exc", "res")

    def __init__(self, res: Any, exc: BaseException | None = None) -> None:
        self.res = res
        self.exc = exc


class _ClientBase:
    def __init__(
        self,
        *,
        max_attempts: int = 3,
        delay: float = 0.2,
        backoff: float = 2.0,
        max_delay: float = 10.0,
        jitter: float | str = "equal",
        codes: Iterable[str] = RETRYABLE_STATUS_CODES,
        idempotent_methods: Iterable[str] | None = None,
        breaker: CircuitBreaker | None = None,
        bulkhead: Bulkhead | None = None,
        propagate: bool = True,
    ) -> None:
        if max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {max_attempts!r}")
        self.max_attempts = max_attempts
        self.delay = delay
        self.backoff = backoff
        self.max_delay = max_delay
        self.jitter = jitter
        self.codes = frozenset(codes)
        self.idempotent_methods = (
            None if idempotent_methods is None else frozenset(idempotent_methods)
        )
        self.breaker = breaker
        self.bulkhead = bulkhead
        self.propagate = propagate

    def _retryable(self, details: Any) -> bool:
        return (
            self.idempotent_methods is None
            or str(getattr(details, "method", "")) in self.idempotent_methods
        )

    def _prepare(self, details: Any) -> Any:
        """Clamp the timeout to the active deadline and add propagation metadata."""
        if not self.propagate:
            return details
        timeout = getattr(details, "timeout", None)
        left = remaining()
        if left is not None:
            timeout = max(left, 0.0) if timeout is None else min(timeout, max(left, 0.0))
        metadata = [(str(k), v) for k, v in (getattr(details, "metadata", None) or ())]
        present = {k.lower() for k, _ in metadata}
        for key, value in propagation.outgoing_headers().items():
            if key.lower() not in present:
                metadata.append((key.lower(), value))
        return _replace(details, timeout=timeout, metadata=metadata)

    def _wait(self, attempt: int) -> float | None:
        """Seconds to sleep before the next attempt, or `None` to give up."""
        if attempt >= self.max_attempts:
            return None
        wait = _compute_delay(attempt, self.delay, self.backoff, self.max_delay, self.jitter)
        left = remaining()
        return None if left is not None and wait >= left else wait

    def _classify(self, res: Any, code: Any) -> _Out:
        if _name(code) in self.codes:
            raise _Transient(res, None)
        return _Out(res)

    def _fail(self, exc: Exception) -> _Out:
        if grpc_transient(exc, codes=self.codes):
            raise _Transient(None, exc) from exc
        return _Out(None, exc)


class GrpcClientInterceptor(_ClientBase):
    """Sync unary-unary client interceptor: retry, breaker, bulkhead, deadline propagation."""

    def _attempt(self, continuation: Callable[..., Any], details: Any, request: Any) -> _Out:
        try:
            res = continuation(details, request)
        except Exception as exc:
            return self._fail(exc)
        code = getattr(res, "code", None)
        return self._classify(res, code() if callable(code) else None)

    def _guarded(self, continuation: Callable[..., Any], details: Any, request: Any) -> _Out:
        def run() -> _Out:
            return self._attempt(continuation, details, request)

        with contextlib.ExitStack() as stack:
            if self.bulkhead is not None:
                stack.enter_context(self.bulkhead)
            return self.breaker.call(run) if self.breaker is not None else run()

    def intercept_unary_unary(
        self, continuation: Callable[..., Any], client_call_details: Any, request: Any
    ) -> Any:
        retryable = self._retryable(client_call_details)
        attempt = 0
        while True:
            attempt += 1
            details = self._prepare(client_call_details)
            try:
                out = self._guarded(continuation, details, request)
            except _Transient as t:
                wait = self._wait(attempt) if retryable else None
                if wait is None:
                    if t.exc is not None:
                        raise t.exc from None
                    return t.res
                time.sleep(wait)
                continue
            if out.exc is not None:
                raise out.exc
            return out.res


class AsyncGrpcClientInterceptor(_ClientBase):
    """``grpc.aio`` unary-unary client interceptor with the same options."""

    async def _attempt(self, continuation: Callable[..., Any], details: Any, request: Any) -> _Out:
        try:
            res = await continuation(details, request)
        except Exception as exc:
            return self._fail(exc)
        code = getattr(res, "code", None)
        value = code() if callable(code) else None
        if inspect.isawaitable(value):
            value = await value
        return self._classify(res, value)

    async def _guarded(self, continuation: Callable[..., Any], details: Any, request: Any) -> _Out:
        async def run() -> _Out:
            return await self._attempt(continuation, details, request)

        async with contextlib.AsyncExitStack() as stack:
            if self.bulkhead is not None:
                await stack.enter_async_context(self.bulkhead)
            out: _Out = await (self.breaker.call(run) if self.breaker is not None else run())
            return out

    async def intercept_unary_unary(
        self, continuation: Callable[..., Any], client_call_details: Any, request: Any
    ) -> Any:
        import asyncio

        retryable = self._retryable(client_call_details)
        attempt = 0
        while True:
            attempt += 1
            details = self._prepare(client_call_details)
            try:
                out = await self._guarded(continuation, details, request)
            except _Transient as t:
                wait = self._wait(attempt) if retryable else None
                if wait is None:
                    if t.exc is not None:
                        raise t.exc from None
                    return t.res
                await asyncio.sleep(wait)
                continue
            if out.exc is not None:
                raise out.exc
            return out.res


def _status(name: str) -> Any:
    """``grpc.StatusCode.<name>`` if grpc is loaded (it is, in a running server), else the name."""
    enum = getattr(sys.modules.get("grpc"), "StatusCode", None)
    return getattr(enum, name, name)


class _ServerBase:
    def __init__(
        self,
        *,
        bulkhead: Bulkhead | None = None,
        shutdown: Any = None,
        trust_deadline: bool = False,
    ) -> None:
        self.bulkhead = bulkhead
        self.shutdown = shutdown
        self.trust_deadline = trust_deadline

    def _draining(self) -> bool:
        return self.shutdown is not None and bool(self.shutdown.shutting_down)

    def _context(self, context: Any) -> Any:
        left = getattr(context, "time_remaining", None)
        return propagation.incoming_context(
            context.invocation_metadata(),
            budget=left() if callable(left) else None,
            trust_deadline=self.trust_deadline,
        )


class GrpcServerInterceptor(_ServerBase):
    """Sync server interceptor: binds propagated context, bulkhead, drain refusal."""

    def intercept_service(self, continuation: Callable[..., Any], handler_call_details: Any) -> Any:
        handler = continuation(handler_call_details)
        inner = getattr(handler, "unary_unary", None)
        if inner is None:
            return handler

        def wrapped(request: Any, context: Any) -> Any:
            if self._draining():
                return context.abort(_status("UNAVAILABLE"), "server is shutting down")
            with contextlib.ExitStack() as stack:
                if self.bulkhead is not None:
                    try:
                        stack.enter_context(self.bulkhead)
                    except BulkheadFull:
                        return context.abort(_status("RESOURCE_EXHAUSTED"), "server is at capacity")
                stack.enter_context(self._context(context))
                return inner(request, context)

        return _replace(handler, unary_unary=wrapped)


class AsyncGrpcServerInterceptor(_ServerBase):
    """``grpc.aio`` server interceptor with the same options."""

    async def intercept_service(
        self, continuation: Callable[..., Awaitable[Any]], handler_call_details: Any
    ) -> Any:
        handler = await continuation(handler_call_details)
        inner = getattr(handler, "unary_unary", None)
        if inner is None:
            return handler

        async def wrapped(request: Any, context: Any) -> Any:
            if self._draining():
                return await context.abort(_status("UNAVAILABLE"), "server is shutting down")
            async with contextlib.AsyncExitStack() as stack:
                if self.bulkhead is not None:
                    try:
                        await stack.enter_async_context(self.bulkhead)
                    except BulkheadFull:
                        return await context.abort(
                            _status("RESOURCE_EXHAUSTED"), "server is at capacity"
                        )
                stack.enter_context(self._context(context))
                return await inner(request, context)

        return _replace(handler, unary_unary=wrapped)
