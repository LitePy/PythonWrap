"""0.7.0 LLM features: budget shadow/soft limits, context overflow, policy(shadow=True)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from python_wrap import _core
from python_wrap.bulkhead import Bulkhead, limit_concurrency
from python_wrap.circuit import CircuitBreaker, circuit_breaker
from python_wrap.errors import CircuitOpenError, RateLimitExceeded
from python_wrap.llm import (
    Budget,
    BudgetExceeded,
    Spend,
    is_context_overflow,
    llm_retry,
    llm_transient,
)
from python_wrap.policy import policy
from python_wrap.ratelimit import RateLimiter, rate_limit


def reply(tokens: int = 100) -> dict[str, Any]:
    return {"usage": {"input_tokens": tokens // 2, "output_tokens": tokens // 2}}


@pytest.fixture
def events() -> Iterator[list[Any]]:
    seen: list[Any] = []
    _core.listeners.append(seen.append)
    yield seen
    if seen.append in _core.listeners:
        _core.listeners.remove(seen.append)


def names(events: list[Any]) -> list[str]:
    return [e.name for e in events]


# ------------------------------------------------------------------ shadow budget


def test_shadow_budget_lets_calls_through_and_emits(events: list[Any]) -> None:
    spend = Budget(tokens=100, shadow=True, name="b")

    @spend
    def ask() -> dict[str, Any]:
        return reply(100)

    ask()
    ask()  # over the limit: proceeds
    assert spend.spent().tokens == 200
    would = [e for e in events if e.name == "budget.would_exceed"]
    assert len(would) == 1
    assert would[0].function == "b"
    assert would[0].fields["limit_tokens"] == 100


def test_enforcing_budget_still_raises() -> None:
    @Budget(tokens=10)
    def ask() -> dict[str, Any]:
        return reply(10)

    ask()
    with pytest.raises(BudgetExceeded):
        ask()


def test_shadow_budget_async(events: list[Any]) -> None:
    @Budget(tokens=10, shadow=True)
    async def ask() -> dict[str, Any]:
        return reply(10)

    async def main() -> None:
        await ask()
        await ask()

    asyncio.run(main())
    assert "budget.would_exceed" in names(events)


# ------------------------------------------------------------------ soft limit


def test_soft_limit_fires_once_and_reports(events: list[Any]) -> None:
    calls: list[tuple[str, Spend]] = []
    b = Budget(tokens=1000, soft_ratio=0.5, on_soft_limit=lambda s, sp: calls.append((s, sp)))

    @b
    def ask() -> dict[str, Any]:
        return reply(300)

    ask()
    assert not b.is_soft_exceeded()
    ask()  # 600 >= 500
    assert b.is_soft_exceeded()
    ask()
    assert len(calls) == 1
    assert calls[0][1].tokens == 600
    soft = [e for e in events if e.name == "budget.soft_limit"]
    assert len(soft) == 1
    assert soft[0].fields["ratio"] == pytest.approx(0.6)
    b.reset()
    assert not b.is_soft_exceeded()
    ask()
    ask()
    assert len(calls) == 2


def test_soft_callback_error_is_swallowed() -> None:
    def boom(scope: str, spend: Spend) -> None:
        raise RuntimeError("boom")

    b = Budget(tokens=100, soft_ratio=0.1, on_soft_limit=boom)

    @b
    def ask() -> dict[str, Any]:
        return reply(50)

    assert ask() == reply(50)


def test_soft_exceeded_per_key_and_run() -> None:
    b = Budget(tokens=100, per="key", key=lambda u: u, soft_ratio=0.5)
    b.record(reply(60), key="ann")
    assert b.is_soft_exceeded(key="ann")
    assert not b.is_soft_exceeded(key="bob")
    r = Budget(tokens=100, per="run", soft_ratio=0.5)
    with r.run() as scope:
        r.record(reply(60))
        assert r.is_soft_exceeded()
        assert r.is_soft_exceeded(run=scope)
    assert not Budget(tokens=10).is_soft_exceeded()


def test_soft_ratio_validation() -> None:
    for bad in (0, 1, -0.1, 1.5):
        with pytest.raises(ValueError):
            Budget(tokens=10, soft_ratio=bad)
    with pytest.raises(ValueError):
        Budget(tokens=10, on_soft_limit=lambda s, sp: None)


# ------------------------------------------------------------------ context overflow


class ApiError(Exception):
    def __init__(
        self, message: str, status_code: int | None = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class ValidationException(Exception):
    pass


@pytest.mark.parametrize(
    "exc",
    [
        ApiError("bad", 400, code="context_length_exceeded"),
        ApiError("This model's maximum context length is 8192 tokens", 400),
        ApiError("prompt is too long: 250000 tokens > 200000 maximum", 400),
        ApiError("max_tokens: 100000 > 64000, which is the maximum allowed", 400),
        ApiError("INVALID_ARGUMENT: input exceeds the maximum number of tokens", 400),
        ApiError("INVALID_ARGUMENT: the token count is over the limit", 400),
        ValidationException("Input is too long: too many input tokens"),
    ],
)
def test_is_context_overflow_true(exc: Exception) -> None:
    assert is_context_overflow(exc)
    assert not llm_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        ApiError("Request too large on tokens per min (TPM)", 429),
        ApiError("overloaded", 529),
        ApiError("invalid api key", 401),
        ConnectionError("reset"),
        ValidationException("bad region"),
    ],
)
def test_is_context_overflow_false(exc: Exception) -> None:
    assert not is_context_overflow(exc)


def test_overflow_never_transient_even_on_5xx() -> None:
    assert not llm_transient(ApiError("prompt is too long", 500))


def test_llm_retry_compacts_once_sync() -> None:
    seen: list[str] = []

    def compact(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        return (args[0][:3],), kwargs

    @llm_retry(max_attempts=3, on_context_overflow=compact)
    def ask(prompt: str) -> str:
        seen.append(prompt)
        if len(prompt) > 3:
            raise ApiError("prompt is too long", 400)
        return prompt

    assert ask("abcdef") == "abc"
    assert seen == ["abcdef", "abc"]


def test_llm_retry_compaction_only_once_and_without_hook() -> None:
    n = 0

    def same(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        return args, kwargs

    @llm_retry(max_attempts=3, on_context_overflow=same)
    def ask() -> None:
        nonlocal n
        n += 1
        raise ApiError("prompt is too long", 400)

    with pytest.raises(ApiError):
        ask()
    assert n == 2

    @llm_retry(max_attempts=3)
    def plain() -> None:
        raise ApiError("prompt is too long", 400)

    with pytest.raises(ApiError):
        plain()


def test_llm_retry_compacts_async() -> None:
    seen: list[int] = []

    def compact(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        return (), {"size": 1}

    @llm_retry(max_attempts=3, on_context_overflow=compact)
    async def ask(size: int) -> int:
        seen.append(size)
        if size > 1:
            raise ApiError("maximum context length", 400)
        return size

    assert asyncio.run(ask(9)) == 1
    assert seen == [9, 1]


# ------------------------------------------------------------------ policy(shadow=True)


def test_policy_shadow_clones_instances_and_keeps_original(events: list[Any]) -> None:
    breaker = CircuitBreaker(failure_threshold=1, name="brk")
    limiter = RateLimiter(1, 60.0, name="lim")
    bulk = Bulkhead(1, name="bulk")
    budget = Budget(tokens=10, name="bud")
    p = policy(breaker=breaker, limiter=limiter, bulkhead=bulk, guard=budget, shadow=True)
    assert p.shadow
    assert "shadow" in repr(p)

    calls = 0

    @p
    def ask() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("x")
        return reply(50)

    with pytest.raises(ValueError):
        ask()
    ask()  # breaker, limiter and budget would refuse; shadow lets it through
    ask()
    assert not (breaker.shadow or limiter.shadow or bulk.shadow or budget.shadow)
    assert "rate_limit.would_reject" in names(events)
    assert "budget.would_exceed" in names(events)


def test_policy_shadow_original_still_enforces() -> None:
    limiter = RateLimiter(1, 60.0)
    shadowed = policy(limiter=limiter, shadow=True)(lambda: 1)
    enforced = policy(limiter=limiter)(lambda: 2)
    assert shadowed() == 1
    assert shadowed() == 1
    with pytest.raises(RateLimitExceeded):
        enforced()  # the shadow clone shares the window and already used the slot


def test_policy_shadow_factory_decorators() -> None:
    @policy(limiter=rate_limit(1, 60.0), breaker=circuit_breaker(failure_threshold=1), shadow=True)
    def fn() -> int:
        return 1

    assert fn() == 1
    assert fn() == 1

    @policy(bulkhead=limit_concurrency(1), shadow=True)
    async def afn() -> int:
        return 2

    assert asyncio.run(afn()) == 2


def test_policy_shadow_breaker_never_opens() -> None:
    @policy(breaker=CircuitBreaker(failure_threshold=1, name="b2"), shadow=True)
    def fn() -> None:
        raise ValueError

    for _ in range(3):
        with pytest.raises(ValueError):
            fn()  # never CircuitOpenError


def test_policy_without_shadow_enforces() -> None:
    @policy(breaker=CircuitBreaker(failure_threshold=1))
    def fn() -> None:
        raise ValueError

    with pytest.raises(ValueError):
        fn()
    with pytest.raises(CircuitOpenError):
        fn()


def test_policy_with_shadow_and_unsupported_decorator() -> None:
    p = policy(limiter=RateLimiter(1, 60.0))
    assert not p.shadow
    assert p.with_(shadow=True).shadow

    def custom(f: Any) -> Any:
        return f

    with pytest.raises(TypeError, match="audit-only"):
        policy(limiter=custom, shadow=True)(lambda: 1)
