"""Bedrock converse adapter and mcp_guard limiter / per-tool breaker / audit tape."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

from python_wrap import CircuitBreaker, CircuitOpenError, mcp_guard
from python_wrap.adapters import GuardedBedrock, guard_bedrock
from python_wrap.errors import RateLimitExceeded
from python_wrap.genai import AuditTape
from python_wrap.llm import Budget, BudgetExceeded, StreamTimeout
from python_wrap.mcp_guard import _BREAKERS
from python_wrap.ratelimit import RateLimiter
from python_wrap.testing import FakeClock


class ClientError(Exception):
    """The shape of botocore's ClientError."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


def usage(inp: int, out: int) -> dict[str, int]:
    return {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out}


def reply(inp: int = 20, out: int = 5) -> dict[str, Any]:
    return {"output": {"message": {"content": [{"text": "hi"}]}}, "usage": usage(inp, out)}


class FakeBedrock:
    def __init__(self, script: list[Any] | None = None, events: list[Any] | None = None) -> None:
        self.script = list(script or [])
        self.events = events or []
        self.calls = 0
        self.region = "us-east-1"

    def converse(self, **kwargs: Any) -> Any:
        self.calls += 1
        step = self.script.pop(0) if self.script else reply()
        if isinstance(step, BaseException):
            raise step
        return step

    def converse_stream(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {"stream": iter(self.events), "ResponseMetadata": {}}

    def invoke_model(self, **kwargs: Any) -> str:
        return "raw"


def test_converse_success_and_passthrough() -> None:
    guarded = guard_bedrock(FakeBedrock())
    assert isinstance(guarded, GuardedBedrock)
    assert guarded.converse(modelId="m-1", messages=[])["usage"]["inputTokens"] == 20
    assert guarded.region == "us-east-1"
    assert guarded.invoke_model() == "raw"


@pytest.mark.parametrize(
    "code", ["ThrottlingException", "ServiceUnavailableException", "ModelTimeoutException"]
)
def test_converse_retries_transient_errors(code: str, fake_clock: FakeClock) -> None:
    client = FakeBedrock([ClientError(code), ClientError(code), reply()])
    assert guard_bedrock(client, attempts=4).converse(modelId="m-1")["output"]
    assert client.calls == 3


def test_converse_does_not_retry_validation_errors(fake_clock: FakeClock) -> None:
    client = FakeBedrock([ClientError("ValidationException")])
    with pytest.raises(ClientError):
        guard_bedrock(client).converse(modelId="m-1")
    assert client.calls == 1


def test_converse_budget_tokens_and_usd() -> None:
    spend = Budget(tokens=30)
    guarded = guard_bedrock(FakeBedrock([reply(20, 5), reply(20, 5)]), budget=spend)
    guarded.converse(modelId="m-1")
    assert spend.spent().tokens == 25
    guarded.converse(modelId="m-1")  # 50 spent: now over
    with pytest.raises(BudgetExceeded):
        guarded.converse(modelId="m-1")
    priced = Budget(usd=100.0, prices={"m-1": (1_000_000, 0)})
    guard_bedrock(FakeBedrock([reply(10, 0)]), budget=priced).converse(modelId="m-1")
    assert priced.spent().usd == pytest.approx(10.0)


def test_converse_stream_yields_events_and_charges_final_usage() -> None:
    events = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"delta": {"text": "Hel"}}},
        {"contentBlockDelta": {"delta": {"text": "lo"}}},
        {"metadata": {"usage": usage(30, 4)}},
    ]
    spend = Budget(tokens=1_000)
    guarded = guard_bedrock(FakeBedrock(events=events), budget=spend)
    response = guarded.converse_stream(modelId="m-1", messages=[])
    assert list(response["stream"]) == events
    assert spend.spent().tokens == 34
    assert response["ResponseMetadata"] == {}


def test_converse_stream_timeout_first_token() -> None:
    def slow() -> Iterator[Any]:
        time.sleep(0.3)
        yield {"messageStart": {}}

    client = FakeBedrock()
    client.converse_stream = lambda **kw: {"stream": slow()}  # type: ignore[method-assign]
    stream = guard_bedrock(client, first_token=0.05).converse_stream(modelId="m-1")["stream"]
    with pytest.raises(StreamTimeout):
        list(stream)


# ----------------------------------------------------------------------------- mcp_guard


@pytest.fixture(autouse=True)
def fresh_breakers() -> Any:
    _BREAKERS.clear()
    yield
    _BREAKERS.clear()


def tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if name == "boom":
        raise ConnectionError("down")
    return {"content": [], "isError": name == "bad"}


def test_mcp_limiter_and_tool_limiters() -> None:
    guarded = mcp_guard(
        tool, server="s", breaker=False, limiter=RateLimiter(3, 60.0),
        tool_limiters={"slow": RateLimiter(1, 60.0)},
    )  # fmt: skip
    guarded("slow", {})
    with pytest.raises(RateLimitExceeded):
        guarded("slow", {})
    guarded("fast", {})  # the third server-wide slot
    with pytest.raises(RateLimitExceeded):
        guarded("fast", {})


def test_mcp_tool_breakers_isolate_a_failing_tool() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    guarded = mcp_guard(tool, server="s", breaker=False, tool_breakers={"boom": breaker})
    with pytest.raises(ConnectionError):
        guarded("boom", {})
    with pytest.raises(CircuitOpenError):
        guarded("boom", {})
    assert guarded("other", {})["isError"] is False


def test_mcp_server_breaker_object_still_works() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    guarded = mcp_guard(tool, server="s", breaker=breaker)
    with pytest.raises(ConnectionError):
        guarded("boom", {})
    with pytest.raises(CircuitOpenError):
        guarded("ok", {})


def test_mcp_tape_records_calls_redacted() -> None:
    tape = AuditTape()
    guarded = mcp_guard(tool, server="s", breaker=False, tape=tape)
    guarded("ok", {"q": "x", "api_key": "sk-secret"})
    guarded("bad", {})
    with pytest.raises(ConnectionError):
        guarded("boom", {})
    first, second, third = tape.records()
    assert (first.kind, first.name, first.status) == ("tool", "ok", "ok")
    assert "sk-secret" not in str(first.input) and first.input["arguments"]["q"] == "x"
    assert second.status == "error" and second.error is not None
    assert third.status == "error" and third.error is not None
    assert third.error["type"] == "ConnectionError" and third.latency >= 0


@pytest.mark.asyncio
async def test_mcp_async_tape_and_limiter() -> None:
    async def acall(name: str, arguments: dict[str, Any] | None = None) -> Any:
        return {"isError": False}

    tape = AuditTape()
    guarded = mcp_guard(acall, server="s", breaker=False, tape=tape, limiter=RateLimiter(1, 60.0))
    await guarded("t", {})
    with pytest.raises(RateLimitExceeded):
        await guarded("t", {})
    assert [r.name for r in tape.records()] == ["t", "t"]
