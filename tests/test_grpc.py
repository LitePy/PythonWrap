"""Tests for python_wrap.grpc (duck-typed: no grpc import)."""

from __future__ import annotations

import enum
from collections import namedtuple
from types import SimpleNamespace
from typing import Any

import pytest

from python_wrap.bulkhead import Bulkhead
from python_wrap.circuit import CircuitBreaker
from python_wrap.deadline import deadline, remaining
from python_wrap.errors import CircuitOpenError
from python_wrap.grpc import (
    RETRYABLE_STATUS_CODES,
    AsyncGrpcClientInterceptor,
    AsyncGrpcServerInterceptor,
    GrpcClientInterceptor,
    GrpcServerInterceptor,
    grpc_status_code,
    grpc_transient,
)
from python_wrap.logs import current_log_context, log_context


class Code(enum.Enum):
    OK = 0
    INVALID_ARGUMENT = 3
    UNAVAILABLE = 14


class RpcErr(Exception):
    def __init__(self, code: Any) -> None:
        super().__init__(str(code))
        self._code = code

    def code(self) -> Any:
        return self._code


class AioErr(RpcErr):
    pass


Details = namedtuple("Details", "method timeout metadata credentials wait_for_ready compression")
Handler = namedtuple("Handler", "unary_unary request_deserializer")


def details(method: str = "/p.S/Get", timeout: float | None = None, metadata: Any = None) -> Any:
    return Details(method, timeout, metadata, None, None, None)


def fast(**kw: Any) -> dict[str, Any]:
    return {"delay": 0, "jitter": 0, **kw}


def scripted(outcomes: list[Any], seen: list[Any] | None = None) -> Any:
    items = list(outcomes)

    def cont(d: Any, request: Any) -> Any:
        if seen is not None:
            seen.append(d)
        item = items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return cont


def ascripted(outcomes: list[Any], seen: list[Any] | None = None) -> Any:
    sync = scripted(outcomes, seen)

    async def cont(d: Any, request: Any) -> Any:
        return sync(d, request)

    return cont


def test_status_code() -> None:
    assert grpc_status_code(RpcErr(Code.UNAVAILABLE)) == "UNAVAILABLE"
    assert grpc_status_code(RpcErr("DEADLINE_EXCEEDED")) == "DEADLINE_EXCEEDED"
    assert grpc_status_code(RpcErr("StatusCode.ABORTED")) == "ABORTED"
    assert grpc_status_code(ValueError("x")) is None
    assert grpc_status_code(AioErr(Code.INVALID_ARGUMENT)) == "INVALID_ARGUMENT"


def test_transient() -> None:
    assert "UNAVAILABLE" in RETRYABLE_STATUS_CODES
    assert grpc_transient(RpcErr(Code.UNAVAILABLE))
    assert not grpc_transient(RpcErr(Code.INVALID_ARGUMENT))
    assert not grpc_transient(KeyError())
    assert grpc_transient(RpcErr(Code.INVALID_ARGUMENT), codes=["INVALID_ARGUMENT"])


def test_sync_retries_unavailable() -> None:
    seen: list[Any] = []
    cont = scripted([RpcErr(Code.UNAVAILABLE), RpcErr(Code.UNAVAILABLE), "ok"], seen)
    assert GrpcClientInterceptor(**fast()).intercept_unary_unary(cont, details(), "r") == "ok"
    assert len(seen) == 3


def test_sync_gives_up_and_raises() -> None:
    cont = scripted([RpcErr(Code.UNAVAILABLE)] * 2)
    with pytest.raises(RpcErr):
        GrpcClientInterceptor(**fast(max_attempts=2)).intercept_unary_unary(cont, details(), "r")


def test_sync_no_retry_invalid_argument() -> None:
    seen: list[Any] = []
    cont = scripted([RpcErr(Code.INVALID_ARGUMENT), "ok"], seen)
    with pytest.raises(RpcErr):
        GrpcClientInterceptor(**fast()).intercept_unary_unary(cont, details(), "r")
    assert len(seen) == 1


def test_sync_failed_call_object_is_retried_and_returned() -> None:
    bad = SimpleNamespace(code=lambda: Code.UNAVAILABLE)
    good = SimpleNamespace(code=lambda: Code.OK)
    ic = GrpcClientInterceptor(**fast())
    assert ic.intercept_unary_unary(scripted([bad, good]), details(), "r") is good
    assert ic.intercept_unary_unary(scripted([bad] * 3), details(), "r") is bad


def test_sync_idempotent_methods() -> None:
    ic = GrpcClientInterceptor(**fast(idempotent_methods=["/p.S/Get"]))
    seen: list[Any] = []
    cont = scripted([RpcErr(Code.UNAVAILABLE), "ok"], seen)
    assert ic.intercept_unary_unary(cont, details("/p.S/Get"), "r") == "ok"
    cont = scripted([RpcErr(Code.UNAVAILABLE), "ok"])
    with pytest.raises(RpcErr):
        ic.intercept_unary_unary(cont, details("/p.S/Create"), "r")


def test_sync_breaker_opens() -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=60)
    ic = GrpcClientInterceptor(**fast(max_attempts=1, breaker=breaker))
    for _ in range(2):
        with pytest.raises(RpcErr):
            ic.intercept_unary_unary(scripted([RpcErr(Code.UNAVAILABLE)]), details(), "r")
    with pytest.raises(CircuitOpenError):
        ic.intercept_unary_unary(scripted(["ok"]), details(), "r")


def test_sync_breaker_ignores_non_transient() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    ic = GrpcClientInterceptor(**fast(max_attempts=1, breaker=breaker))
    with pytest.raises(RpcErr):
        ic.intercept_unary_unary(scripted([RpcErr(Code.INVALID_ARGUMENT)]), details(), "r")
    assert ic.intercept_unary_unary(scripted(["ok"]), details(), "r") == "ok"


def test_sync_bulkhead_released() -> None:
    bh = Bulkhead(1, max_waiting=0)
    ic = GrpcClientInterceptor(**fast(bulkhead=bh))

    def cont(d: Any, r: Any) -> Any:
        assert bh.active == 1
        return "ok"

    assert ic.intercept_unary_unary(cont, details(), "r") == "ok"
    assert bh.active == 0


def test_sync_propagation() -> None:
    seen: list[Any] = []
    ic = GrpcClientInterceptor(**fast())
    with log_context(request_id="req-1"), deadline(5):
        ic.intercept_unary_unary(
            scripted(["ok"], seen), details(timeout=60, metadata=[("a", "b")]), "r"
        )
    d = seen[0]
    assert d.timeout <= 5
    meta = dict(d.metadata)
    assert meta["a"] == "b"
    assert meta["x-request-id"] == "req-1"
    assert "x-request-deadline" in meta


def test_sync_no_propagate() -> None:
    seen: list[Any] = []
    ic = GrpcClientInterceptor(**fast(propagate=False))
    with log_context(request_id="req-1"), deadline(5):
        ic.intercept_unary_unary(scripted(["ok"], seen), details(timeout=60), "r")
    assert seen[0].timeout == 60
    assert seen[0].metadata is None


def test_sync_stops_when_deadline_spent() -> None:
    seen: list[Any] = []
    cont = scripted([RpcErr(Code.UNAVAILABLE)] * 3, seen)
    with deadline(0.5), pytest.raises(RpcErr):
        GrpcClientInterceptor(delay=10, jitter=0).intercept_unary_unary(cont, details(), "r")
    assert len(seen) == 1


def test_bad_max_attempts() -> None:
    with pytest.raises(ValueError):
        GrpcClientInterceptor(max_attempts=0)


async def test_async_retries_and_no_retry() -> None:
    ic = AsyncGrpcClientInterceptor(**fast())
    seen: list[Any] = []
    cont = ascripted([AioErr(Code.UNAVAILABLE), "ok"], seen)
    assert await ic.intercept_unary_unary(cont, details(), "r") == "ok"
    assert len(seen) == 2
    seen.clear()
    cont = ascripted([AioErr(Code.INVALID_ARGUMENT)], seen)
    with pytest.raises(AioErr):
        await ic.intercept_unary_unary(cont, details(), "r")
    assert len(seen) == 1


async def test_async_awaitable_code_on_call() -> None:
    async def code() -> Any:
        return Code.UNAVAILABLE

    bad = SimpleNamespace(code=code)
    ic = AsyncGrpcClientInterceptor(**fast(max_attempts=2))
    assert await ic.intercept_unary_unary(ascripted([bad, "ok"]), details(), "r") == "ok"


async def test_async_breaker_and_bulkhead() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    bh = Bulkhead(1, max_waiting=0)
    ic = AsyncGrpcClientInterceptor(**fast(max_attempts=1, breaker=breaker, bulkhead=bh))
    with pytest.raises(AioErr):
        await ic.intercept_unary_unary(ascripted([AioErr(Code.UNAVAILABLE)]), details(), "r")
    assert bh.active == 0
    with pytest.raises(CircuitOpenError):
        await ic.intercept_unary_unary(ascripted(["ok"]), details(), "r")


async def test_async_propagation() -> None:
    seen: list[Any] = []
    ic = AsyncGrpcClientInterceptor(**fast())
    with log_context(request_id="req-2"), deadline(5):
        await ic.intercept_unary_unary(ascripted(["ok"], seen), details(timeout=60), "r")
    assert seen[0].timeout <= 5
    assert dict(seen[0].metadata)["x-request-id"] == "req-2"


class Ctx:
    def __init__(self, metadata: Any = (), left: float | None = None) -> None:
        self.md = metadata
        self.left = left
        self.aborted: tuple[Any, str] | None = None

    def invocation_metadata(self) -> Any:
        return self.md

    def time_remaining(self) -> float | None:
        return self.left

    def abort(self, code: Any, msg: str) -> Any:
        self.aborted = (code, msg)
        raise RpcErr(code)


class AsyncCtx(Ctx):
    async def abort(self, code: Any, msg: str) -> Any:  # type: ignore[override]
        self.aborted = (code, msg)
        raise RpcErr(code)


def test_server_binds_context() -> None:
    got: dict[str, Any] = {}

    def fn(request: Any, context: Any) -> str:
        got["left"] = remaining()
        got["rid"] = current_log_context().get("request_id")
        return "done"

    h = GrpcServerInterceptor().intercept_service(lambda d: Handler(fn, None), details())
    assert h.unary_unary("r", Ctx([("x-request-id", "abc")], left=3.0)) == "done"
    assert got["left"] is not None and got["left"] <= 3.0
    assert got["rid"] == "abc"
    assert h.request_deserializer is None
    assert remaining() is None


def test_server_trusts_shorter_header_deadline() -> None:
    got: list[Any] = []
    ic = GrpcServerInterceptor(trust_deadline=True)
    h = ic.intercept_service(
        lambda d: Handler(lambda r, c: got.append(remaining()), None), details()
    )
    h.unary_unary("r", Ctx([("x-request-deadline", "500")], left=30.0))
    assert got[0] <= 0.5


def test_server_passthrough_when_no_unary_handler() -> None:
    assert GrpcServerInterceptor().intercept_service(lambda d: None, details()) is None


def test_server_shutdown_aborts() -> None:
    ic = GrpcServerInterceptor(shutdown=SimpleNamespace(shutting_down=True))
    h = ic.intercept_service(lambda d: Handler(lambda r, c: "x", None), details())
    ctx = Ctx()
    with pytest.raises(RpcErr):
        h.unary_unary("r", ctx)
    assert ctx.aborted is not None and ctx.aborted[0] == "UNAVAILABLE"


def test_server_bulkhead_full_aborts() -> None:
    bh = Bulkhead(1, max_waiting=0)
    inner_ctx = Ctx()

    def fn(r: Any, c: Any) -> Any:
        with pytest.raises(RpcErr):
            h.unary_unary("r", inner_ctx)
        return "outer"

    h = GrpcServerInterceptor(bulkhead=bh).intercept_service(lambda d: Handler(fn, None), details())
    assert h.unary_unary("r", Ctx()) == "outer"
    assert inner_ctx.aborted is not None and inner_ctx.aborted[0] == "RESOURCE_EXHAUSTED"
    assert bh.active == 0


async def test_async_server() -> None:
    got: dict[str, Any] = {}

    async def fn(request: Any, context: Any) -> str:
        got["left"] = remaining()
        return "done"

    async def cont(d: Any) -> Any:
        return Handler(fn, None)

    ic = AsyncGrpcServerInterceptor(bulkhead=Bulkhead(1, max_waiting=0))
    h = await ic.intercept_service(cont, details())
    assert await h.unary_unary("r", AsyncCtx([], left=2.0)) == "done"
    assert got["left"] <= 2.0


async def test_async_server_shutdown_and_full() -> None:
    async def fn(request: Any, context: Any) -> str:
        return "x"

    async def cont(d: Any) -> Any:
        return Handler(fn, None)

    drain = AsyncGrpcServerInterceptor(shutdown=SimpleNamespace(shutting_down=True))
    h = await drain.intercept_service(cont, details())
    ctx = AsyncCtx()
    with pytest.raises(RpcErr):
        await h.unary_unary("r", ctx)
    assert ctx.aborted is not None and ctx.aborted[0] == "UNAVAILABLE"

    bh = Bulkhead(1, max_waiting=0)
    h = await AsyncGrpcServerInterceptor(bulkhead=bh).intercept_service(cont, details())
    async with bh:
        ctx = AsyncCtx()
        with pytest.raises(RpcErr):
            await h.unary_unary("r", ctx)
    assert ctx.aborted is not None and ctx.aborted[0] == "RESOURCE_EXHAUSTED"
