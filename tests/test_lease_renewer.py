"""Shared lease renewal: one renewal thread per process, renewals on time, losses detected."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from python_wrap import AlreadyRunning, Bulkhead, Lease, LeaseLost
from python_wrap.coordination import _poll_delay


class FakeStore:
    """In-memory lease store with real TTL expiry; counts calls for assertions."""

    def __init__(self, *, renew_ok: bool = True, busy: bool = False) -> None:
        self.holders: dict[str, tuple[str, float]] = {}
        self.acquire_calls = self.renew_calls = 0
        self.renew_ok, self.busy = renew_ok, busy
        self._lock = threading.Lock()

    def acquire(self, key: str, token: str, ttl: float, limit: int = 1) -> bool:
        with self._lock:
            self.acquire_calls += 1
            now = time.monotonic()
            live = {t: exp for t, exp in self.holders.values() if exp > now}
            if self.busy or (token not in live and len(live) >= limit):
                return False
            self.holders[token] = (token, now + ttl)
            return True

    def renew(self, key: str, token: str, ttl: float) -> bool:
        with self._lock:
            self.renew_calls += 1
            held = self.holders.get(token)
            if not self.renew_ok or held is None or held[1] <= time.monotonic():
                return False
            self.holders[token] = (token, time.monotonic() + ttl)
            return True

    def release(self, key: str, token: str) -> bool:
        with self._lock:
            return self.holders.pop(token, None) is not None

    def holds(self, token: str) -> bool:
        return token in self.holders and self.holders[token][1] > time.monotonic()


def _renewer_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "python-wrap-lease-renewer"]


def test_shared_bulkhead_starts_one_thread_for_many_calls(monkeypatch: pytest.MonkeyPatch):
    started: list[Any] = []
    real_start = threading.Thread.start

    def counting_start(self: threading.Thread) -> None:
        started.append(self)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", counting_start)
    bulkhead = Bulkhead(8, name="renewer-threads", backend=FakeStore())
    for _ in range(1000):
        with bulkhead:
            pass
    assert len(started) <= 1
    assert len(_renewer_threads()) <= 1


def test_long_call_is_renewed():
    store = FakeStore()
    lease = Lease("long", backend=store, ttl=0.3)
    with lease:
        time.sleep(1.0)  # several TTLs: only renewal keeps the lease alive
        assert store.holds(lease.token)
        assert not lease.lost
    assert not store.holds(lease.token)
    renews = store.renew_calls
    time.sleep(0.5)
    assert store.renew_calls == renews  # released leases are no longer renewed


def test_lost_lease_detected_by_renewer():
    store = FakeStore(renew_ok=False)
    lease = Lease("lost", backend=store, ttl=0.3)
    with pytest.raises(LeaseLost), lease:
        deadline = time.monotonic() + 2.0
        while not lease.lost and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lease.lost
    renews = store.renew_calls
    time.sleep(0.5)
    assert store.renew_calls == renews  # a lost lease is dropped from the renewer


def test_lease_past_its_ttl_before_renewal_is_marked_lost():
    store = FakeStore()
    lease = Lease("late", backend=store, ttl=0.2)
    with lease:
        lease._deadline = time.monotonic() - 1  # renewal would start after expiry
        lease._renew()
        assert lease.lost
        assert store.renew_calls == 0
        lease.lost = False  # keep the exit path from raising for this unit check


def test_wait_poll_backs_off():
    store = FakeStore(busy=True)
    lease = Lease("busy", backend=store, ttl=60, wait=True, timeout=1.0)
    with pytest.raises(AlreadyRunning), lease:
        pass
    # A fixed 50 ms poll made about 20 attempts in one second; back-off makes about 6.
    assert 3 <= store.acquire_calls <= 8


@pytest.mark.parametrize(("attempt", "ttl", "left"), [(0, 60, None), (9, 60, None), (3, 0.3, 5)])
def test_poll_delay_is_capped(attempt: int, ttl: float, left: float | None):
    delay = _poll_delay(attempt, ttl, left)
    assert 0 < delay <= min(0.6, ttl / 3 * 1.2 + 1e-9)
    assert left is None or delay <= left


def test_degraded_lease_is_never_queued_for_renewal():
    class Down(FakeStore):
        def acquire(self, *args: Any, **kwargs: Any) -> bool:
            raise ConnectionError("store down")

        def release(self, *args: Any, **kwargs: Any) -> bool:
            raise ConnectionError("store down")

    lease = Lease("down", backend=Down(), ttl=0.3, on_backend_error="allow")
    with lease:
        assert lease.degraded
        assert not lease._queued
    assert not lease._queued
