"""Presets, retry budgets and PolicyRegistry accept shared Redis state."""

from __future__ import annotations

import os
from typing import Any

import pytest

from python_wrap.config import configured
from python_wrap.policies import PolicyRegistry
from python_wrap.presets import http_client, third_party_api
from python_wrap.retry import RetryBudget
from python_wrap.shared import RedisRetryBudget, SharedBackends


class FakeRedis:
    """Understands only the budget script; records every other eval and counts calls."""

    def __init__(self) -> None:
        self.req = self.ret = 0
        self.calls = 0
        self.other: list[Any] = []

    def eval(self, script: str, numkeys: int, key: str, *args: Any) -> Any:
        self.calls += 1
        if "'deposit'" not in script:
            self.other.append(key)
            return [b"closed"]
        op, _width, ratio, reserve = args[0], args[1], float(args[2]), float(args[3])
        if op == "deposit":
            self.req += int(args[4]) if len(args) > 4 else 1  # four-argument callers count 1
            return 1
        if op == "totals":
            return [self.req, self.ret]
        if ratio * self.req + reserve - self.ret >= 1:
            self.ret += 1
            return 1
        return 0


def test_retry_budget_backend_is_shared_between_budgets() -> None:
    client = FakeRedis()
    a = RetryBudget(ratio=0, min_per_second=0.2, window=10, backend=RedisRetryBudget(client, "v"))
    b = RetryBudget(ratio=0, min_per_second=0.2, window=10, backend=RedisRetryBudget(client, "v"))
    assert a.try_withdraw() and b.try_withdraw()  # reserve of 2 retries, drawn by two budgets
    assert not a.try_withdraw()
    assert b.stats.retries == 2 and a.stats.rejected == 1


def test_preset_uses_shared_budget_and_breaker_backend() -> None:
    client = FakeRedis()
    pol = http_client("g2-http", shared=client)
    layers = {layer.role: layer for layer in pol.explain().layers}
    assert layers["breaker"].settings["shared"] is True


def test_third_party_window_and_configure_default() -> None:
    client = FakeRedis()
    with configured(shared=SharedBackends(client=client)):
        pol = third_party_api("g2-vendor", calls=30, max_concurrent=3)
        layers = {layer.role: layer for layer in pol.explain().layers}
        assert all(layers[r].settings["shared"] for r in ("breaker", "limiter", "bulkhead"))
        registry = PolicyRegistry()
        registry.register("g2-reg", breaker={"failure_threshold": 2})
        assert registry._compiled["g2-reg"].explain().layers[0].settings["shared"] is True


def test_unshared_preset_still_per_process() -> None:
    layers = {layer.role: layer for layer in http_client("g2-local").explain().layers}
    assert layers["breaker"].settings["shared"] is False


def test_thousand_calls_flush_few_deposits() -> None:
    client = FakeRedis()
    backend = RedisRetryBudget(client, "batched", flush_interval=60, flush_every=1000)
    budget = RetryBudget(ratio=0.2, min_per_second=5, backend=backend)
    for _ in range(1000):
        budget.deposit()
    assert client.calls < 10  # the 1000th deposit flushed; nothing else reached the store
    assert budget.stats.requests == 1000  # totals flushes the rest first
    assert client.req == 1000


def test_withdraw_flushes_pending_deposits_first() -> None:
    client = FakeRedis()
    backend = RedisRetryBudget(client, "first", flush_interval=60, flush_every=1000)
    budget = RetryBudget(ratio=0.5, min_per_second=0, backend=backend)
    for _ in range(4):
        budget.deposit()
    assert client.req == 0  # still pending in this process
    # 0.5 * 4 requests allow two retries; the withdrawal must see all four deposits.
    assert [budget.try_withdraw(), budget.try_withdraw(), budget.try_withdraw()] == [
        True,
        True,
        False,
    ]
    assert client.req == 4 and client.ret == 2


def test_deposit_never_raises_when_store_is_down() -> None:
    class Down:
        def eval(self, *args: Any) -> Any:
            raise ConnectionError("store is down")

    backend = RedisRetryBudget(
        Down(), "down", flush_interval=0, flush_every=1, on_backend_error="raise"
    )
    budget = RetryBudget(ratio=0.2, min_per_second=5, backend=backend)
    for _ in range(3):
        budget.deposit()  # a failing store must not fail the call
    assert sum(budget._requests) == 3  # the counts fell back to the local budget
    with pytest.raises(ConnectionError):
        budget.try_withdraw()  # withdrawals keep their "raise" behaviour


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs POSIX fork")
def test_budget_pending_cleared_after_fork() -> None:
    client = FakeRedis()
    backend = RedisRetryBudget(client, "forked", flush_interval=60, flush_every=1000)
    budget = RetryBudget(ratio=0.2, min_per_second=5, backend=backend)
    for _ in range(3):
        budget.deposit()
    pid = os.fork()
    if pid == 0:  # child: the parent's pending deposits are not ours to send
        code = 0
        try:
            if backend._pending != 0 or client.req != 0:
                code = 1
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0
    assert backend._pending == 3  # the parent keeps and later sends its own three
    budget.try_withdraw()
    assert client.req == 3
