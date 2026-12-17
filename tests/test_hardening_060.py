from __future__ import annotations

import math
import signal
import threading
import warnings

import pytest

from python_wrap import SignalTimerConflictWarning, retry, retry_stats, timeout, timeouts
from python_wrap.http import HttpRetryPolicy


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs setitimer")
def test_alarm_warning_as_error_restores_signal_state():
    def foreign(signum, frame):  # a non-default handler triggers the conflict warning
        pass

    old = signal.signal(signal.SIGALRM, foreign)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", SignalTimerConflictWarning)
            with pytest.raises(SignalTimerConflictWarning), timeout(5):
                pytest.fail("body must not run")
        assert signal.getsignal(signal.SIGALRM) is foreign
        assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
        assert timeouts._current_token.get() is None
    finally:
        signal.signal(signal.SIGALRM, old)


def test_worker_pool_refuses_new_threads_past_the_abandoned_cap(monkeypatch):
    monkeypatch.setattr(timeouts, "_MAX_ABANDONED_WORKERS", 2)
    monkeypatch.setattr(timeouts, "_ABANDONED_WARN_AT", 1)
    pool = timeouts._WorkerPool()
    monkeypatch.setattr(timeouts, "_workers", pool)
    release = threading.Event()

    @timeout(0.02, use_signals=False)
    def hung():
        release.wait(5)

    try:
        with (
            pytest.warns(RuntimeWarning, match="still running"),
            pytest.raises(timeouts.TimeoutExpired),
        ):
            hung()
        with pytest.raises(timeouts.TimeoutExpired):
            hung()
        assert pool.stuck == 2
        with pytest.raises(RuntimeError, match="refusing"):
            hung()
    finally:
        release.set()
    for _ in range(300):
        if pool.stuck == 0:
            break
        threading.Event().wait(0.01)
    assert pool.stuck == 0

    @timeout(1, use_signals=False)
    def ok():
        return 1

    assert ok() == 1  # the cap lifts once the hung calls return


@pytest.mark.parametrize("name", ["delay", "backoff", "max_delay", "jitter", "max_time"])
@pytest.mark.parametrize("bad", [True, math.nan, math.inf])
def test_retry_rejects_bool_nan_inf(name, bad):
    with pytest.raises(ValueError):
        retry(**{name: bad})(lambda: None)


def test_retry_rejects_bool_max_attempts():
    with pytest.raises(ValueError):
        retry(max_attempts=True)(lambda: None)


@pytest.mark.parametrize("name", ["delay", "backoff", "max_delay", "max_retry_after", "jitter"])
@pytest.mark.parametrize("bad", [True, math.nan, math.inf])
def test_http_policy_rejects_bool_nan_inf(name, bad):
    with pytest.raises(ValueError):
        HttpRetryPolicy(**{name: bad})


def test_http_policy_rejects_bool_max_attempts():
    with pytest.raises(ValueError):
        HttpRetryPolicy(max_attempts=True)


def test_last_exception_does_not_pin_traceback():
    @retry(max_attempts=2, delay=0, on=ValueError)
    def boom():
        raise ValueError("x")

    with pytest.raises(ValueError):
        boom()
    last = retry_stats(boom).last_exception
    assert isinstance(last, ValueError) and last.args == ("x",)
    assert last.__traceback__ is None and last.__cause__ is None
