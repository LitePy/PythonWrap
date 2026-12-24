"""Priority load shedding: `Bulkhead.permit` and the middleware `priority=` hook."""

from __future__ import annotations

from typing import Any

import pytest

from python_wrap.adaptive import AdaptiveLimiter
from python_wrap.bulkhead import Bulkhead
from python_wrap.errors import BulkheadFull
from python_wrap.events import Event, listening
from python_wrap.web import ResilienceMiddleware, WsgiResilienceMiddleware

# ------------------------------------------------------------------ Bulkhead


def test_validation() -> None:
    for low, normal in ((0, 1), (0.9, 0.8), (0.5, 1.5)):
        with pytest.raises(ValueError):
            Bulkhead(4, low_priority_share=low, normal_priority_share=normal)
    with pytest.raises(ValueError):
        Bulkhead(4).permit("urgent")
    with pytest.raises(ValueError):
        Bulkhead(4).acquire(priority="urgent")


def test_sync_low_shed_early_critical_uses_everything() -> None:
    b = Bulkhead(10, max_waiting=0)  # low share 0.7 -> shed at 7 active
    for _ in range(7):
        b.acquire()
    with pytest.raises(BulkheadFull), b.permit("low"):
        pass
    with b.permit("normal"):  # normal share 1.0: full capacity
        assert b.active == 8
    b.acquire()
    b.acquire()  # 9 active
    with b.permit("critical"):
        assert b.active == 10
        with pytest.raises(BulkheadFull), b.permit("critical"):  # at 100% even critical is rejected
            pass


def test_sync_normal_shed_when_share_lowered() -> None:
    b = Bulkhead(10, max_waiting=0, low_priority_share=0.5, normal_priority_share=0.8)
    for _ in range(8):
        b.acquire()
    with pytest.raises(BulkheadFull):
        b.acquire(priority="normal")
    b.acquire(priority="critical")
    assert b.active == 9


def test_default_without_priority_is_unchanged() -> None:
    b = Bulkhead(4, max_waiting=0)
    for _ in range(4):
        b.acquire()  # no priority: 100% capacity, never shed early
    with pytest.raises(BulkheadFull):
        b.acquire()


def test_shadow_reports_instead_of_shedding() -> None:
    b = Bulkhead(10, max_waiting=0, shadow=True, name="s")
    events: list[Event] = []
    with listening(events.append):
        for _ in range(7):
            b.acquire()
        with b.permit("low"):
            pass
    assert [e.name for e in events] == ["bulkhead.would_reject"]
    assert b.active == 7


async def test_async_priorities() -> None:
    b = Bulkhead(4, max_waiting=0, low_priority_share=0.5)  # low shed at 2
    async with b, b:
        with pytest.raises(BulkheadFull):
            async with b.permit("low"):
                pass
        async with b.permit("normal"), b.permit("critical"):
            assert b.active == 4
    assert b.active == 0
    with pytest.raises(ValueError):
        await b.acquire_async(priority="urgent")


# ------------------------------------------------------------------ middleware


def _gates() -> list[Any]:
    return [
        Bulkhead(2, max_waiting=0, low_priority_share=0.5),
        AdaptiveLimiter(initial=2, min_limit=2, max_limit=2, low_priority_share=0.5),
    ]


def _prio_asgi(scope: dict[str, Any]) -> str:
    for k, v in scope["headers"]:
        if k == b"x-priority":
            return str(v.decode())
    return "normal"


async def _asgi(app: Any, prio: str | None = None) -> tuple[int, dict[str, str]]:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    headers = [(b"x-priority", prio.encode())] if prio else []
    await app({"type": "http", "method": "GET", "headers": headers}, receive, send)
    start = sent[0]
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}


async def _ok_asgi(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


@pytest.mark.parametrize("gate_index", [0, 1])
async def test_asgi_priority_hook(gate_index: int) -> None:
    gate = _gates()[gate_index]
    results: dict[str, Any] = {}

    async def holder(scope: Any, receive: Any, send: Any) -> None:
        # One slot is held (half of 2): low is shed, normal and critical get in.
        inner = ResilienceMiddleware(_ok_asgi, bulkhead=gate, priority=_prio_asgi)
        for p in ("low", "normal", "critical"):
            results[p] = await _asgi(inner, p)
        await _ok_asgi(scope, receive, send)

    assert (await _asgi(ResilienceMiddleware(holder, bulkhead=gate)))[0] == 200
    assert (results["low"][0], results["normal"][0], results["critical"][0]) == (503, 200, 200)
    assert results["low"][1]["content-type"] == "application/problem+json"
    probe = await _asgi(ResilienceMiddleware(_ok_asgi, bulkhead=gate, priority=_prio_asgi), "low")
    assert probe[0] == 200  # idle again: low is admitted


async def test_asgi_without_hook_is_unchanged() -> None:
    gate = Bulkhead(2, max_waiting=0, low_priority_share=0.5)

    async def holder(scope: Any, receive: Any, send: Any) -> None:
        inner = ResilienceMiddleware(_ok_asgi, bulkhead=gate)
        assert (await _asgi(inner, "low"))[0] == 200  # header ignored, full capacity
        await _ok_asgi(scope, receive, send)

    assert (await _asgi(ResilienceMiddleware(holder, bulkhead=gate)))[0] == 200


def _prio_wsgi(environ: dict[str, Any]) -> str:
    return "critical" if environ["PATH_INFO"] == "/health" else "low"


def _wsgi(app: Any, path: str) -> tuple[int, dict[str, str]]:
    out: dict[str, Any] = {}

    def start_response(status: str, hdrs: list[tuple[str, str]], exc_info: Any = None) -> None:
        out["status"], out["headers"] = int(status.split()[0]), {k.lower(): v for k, v in hdrs}

    b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": path}, start_response))
    return out["status"], out["headers"]


def _ok_wsgi(environ: Any, start_response: Any) -> list[bytes]:
    start_response("200 OK", [])
    return [b"ok"]


@pytest.mark.parametrize("gate_index", [0, 1])
def test_wsgi_priority_hook(gate_index: int) -> None:
    gate = _gates()[gate_index]
    results: dict[str, Any] = {}

    def holder(environ: Any, start_response: Any) -> list[bytes]:
        inner = WsgiResilienceMiddleware(_ok_wsgi, bulkhead=gate, priority=_prio_wsgi)
        results["work"] = _wsgi(inner, "/work")
        results["health"] = _wsgi(inner, "/health")
        return _ok_wsgi(environ, start_response)

    assert _wsgi(WsgiResilienceMiddleware(holder, bulkhead=gate), "/")[0] == 200
    assert results["work"][0] == 503
    assert results["work"][1]["content-type"] == "application/problem+json"
    assert results["health"][0] == 200
