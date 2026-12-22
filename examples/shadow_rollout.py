"""Roll out limits safely: shadow mode reports what a limit would reject, without rejecting.

Run every guard with ``shadow=True`` on live traffic, watch the ``*.would_reject`` events,
tune the numbers, then drop ``shadow=True`` to enforce.
"""

import contextlib
from collections import Counter

from python_wrap.bulkhead import Bulkhead
from python_wrap.circuit import CircuitBreaker, CircuitState
from python_wrap.concurrency import RateLimiter
from python_wrap.events import listening

seen: Counter[str] = Counter()

breaker = CircuitBreaker(failure_threshold=2, shadow=True, name="payments")
limiter = RateLimiter(3, 60.0, shadow=True, name="payments-api")
pool = Bulkhead(1, max_waiting=0, shadow=True, name="payments-pool")


@breaker
def charge(fail: bool) -> str:
    if fail:
        raise ConnectionError("payments are down")
    return "charged"


def call_api(fail: bool) -> str:
    with limiter, pool:
        return charge(fail)


with listening(lambda event: seen.update([event.name])):
    for _ in range(2):
        with contextlib.suppress(ConnectionError):
            call_api(True)
    assert breaker.state is CircuitState.OPEN
    # The breaker is open and the 3-call limit is spent, yet nothing is refused.
    results = [call_api(False) for _ in range(3)]
    with pool:  # holds the only slot; the nested call overflows it and still runs
        assert pool.active == 1
        assert call_api(False) == "charged"

assert results == ["charged"] * 3
print("results:", results)
for name in ("circuit.would_reject", "rate_limit.would_reject", "bulkhead.would_reject"):
    print(f"{name}: {seen[name]}")
    assert seen[name] > 0
assert not any(name.endswith(".rejected") for name in seen)
