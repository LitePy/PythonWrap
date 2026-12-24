"""Shed low-priority work first, and report liveness separately from readiness.

A `Bulkhead` with `low_priority_share` turns away ``low`` calls once that share of the slots
is busy, while ``critical`` calls can use every slot. `ResilienceMiddleware(priority=)` picks
the class per request. A tripped `CircuitBreaker` makes the instance *not ready* (stop
sending traffic) but still *live* (do not restart it).
"""

import asyncio

from python_wrap.bulkhead import Bulkhead, BulkheadFull
from python_wrap.circuit import CircuitBreaker
from python_wrap.health import HealthRegistry
from python_wrap.web import ResilienceMiddleware

pool = Bulkhead(4, max_waiting=0, low_priority_share=0.5, name="api-pool")

# Hold 2 of 4 slots: low priority (50 % share) is now shed, normal and critical still run.
with pool.permit("critical"), pool.permit("normal"):
    assert pool.active == 2
    try:
        with pool.permit("low"):
            raise AssertionError("low priority should have been shed")
    except BulkheadFull as exc:
        print("low shed:", exc)
    with pool.permit("normal"), pool.permit("critical"):
        assert pool.active == 4  # critical can use the last slot
print("normal and critical admitted while low was shed")


async def app(scope, receive, send):  # a minimal ASGI app
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def by_path(scope) -> str:
    return "critical" if scope["path"] == "/checkout" else "low"


async def get(wrapped, path: str) -> int:
    status: list[int] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            status.append(msg["status"])

    scope = {"type": "http", "path": path, "method": "GET", "headers": []}
    await wrapped(scope, receive, send)
    return status[0]


async def middleware_demo() -> None:
    busy = Bulkhead(2, max_waiting=0, low_priority_share=0.5, name="edge")
    wrapped = ResilienceMiddleware(app, bulkhead=busy, priority=by_path)
    with busy:  # one of two slots is taken by other traffic
        assert await get(wrapped, "/checkout") == 200
        assert await get(wrapped, "/reports") == 503  # low priority shed as problem+json
    assert await get(wrapped, "/reports") == 200  # idle again
    print("middleware: /checkout 200, /reports shed with 503 under load")


asyncio.run(middleware_demo())

breaker = CircuitBreaker(failure_threshold=1, name="payments")
registry = HealthRegistry()
registry.register("payments", breaker, kind="readiness")
registry.register_check("process", lambda: True, kind="liveness")

assert registry.readiness()["healthy"] and registry.liveness()["healthy"]
breaker.force_open()
ready, live = registry.readiness(), registry.liveness()
print("readiness:", ready["status"], "| liveness:", live["status"])
assert ready["healthy"] is False  # take it out of the load balancer
assert live["healthy"] is True  # but do not restart it
