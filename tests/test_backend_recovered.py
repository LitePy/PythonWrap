"""``backend.recovered`` is emitted once a shared backend answers again after a failure.

Each kind runs its real script against a real redis-server through the
``failing_then_recovering_client`` proxy (conftest): the store fails, the call raises (or
falls back), the store comes back, and the next call must emit the recovery event.
"""

from __future__ import annotations

import uuid

import pytest

from python_wrap.circuit import CircuitBreaker
from python_wrap.coordination import RedisLock
from python_wrap.events import listening
from python_wrap.quotas import Quota, RedisWindow
from python_wrap.retry import RetryBudget
from python_wrap.shared import RedisBreakerState, RedisRetryBudget, SharedBulkhead

KINDS = ["breaker", "window", "quota", "bulkhead", "budget"]


def _operation(kind: str, client: object):
    tag = uuid.uuid4().hex[:8]
    if kind == "breaker":
        breaker = CircuitBreaker(
            name=f"rec-{tag}",
            backend=RedisBreakerState(client, f"rec-{tag}:", state_ttl=0),
            failure_threshold=5,
        )
        return lambda: breaker.call(lambda: "ok")
    if kind == "window":
        window = RedisWindow(client, f"rec-{tag}", calls=100, period=60)
        return window.acquire
    if kind == "quota":
        quota = Quota(100, client=client, key=f"rec-{tag}")
        return quota.take
    if kind == "bulkhead":
        bulkhead = SharedBulkhead(2, backend=RedisLock(client, f"rec-{tag}:"), name=f"rec-{tag}")

        def use() -> None:
            bulkhead.acquire()
            bulkhead.release()

        return use
    if kind == "budget":
        # Deposits are batched in memory, so a withdrawal is the call that reaches the store.
        budget = RetryBudget(backend=RedisRetryBudget(client, f"rec-{tag}"))
        return budget.try_withdraw
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", KINDS)
def test_backend_recovered_event_per_kind(kind, failing_then_recovering_client):
    proxy = failing_then_recovering_client
    use = _operation(kind, proxy)
    events = []
    with listening(events.append):
        use()  # healthy: no recovery event yet
        proxy.down = True
        with pytest.raises(ConnectionError):
            use()
        assert [e.name for e in events if e.name == "backend.error"] == ["backend.error"]
        assert not [e for e in events if e.name == "backend.recovered"]
        proxy.down = False
        use()
        use()  # the second healthy call does not emit again
    recovered = [e for e in events if e.name == "backend.recovered"]
    assert len(recovered) == 1
    assert recovered[0].fields["backend"] == kind
