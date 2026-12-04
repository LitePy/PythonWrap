"""Pins the declared stable core (docs/project/stability.md).

A failure here means a stable-core name, parameter or default changed. That needs a
CHANGELOG entry under *Changed* or *Breaking changes* and an update to the stability page;
it is never a test to "fix" by editing the expectation alone.
"""

from __future__ import annotations

import inspect
import re

import pytest

import python_wrap
from python_wrap import errors, presets
from python_wrap.events import EVENT_NAMES
from python_wrap.policy import ROLES

STABLE_NAMES = [
    "retry", "retrying", "RetryBudget", "RetryState", "retry_after_header", "http_status",
    "attempt_history", "AttemptRecord", "CircuitBreaker", "CircuitState", "circuit_breaker",
    "CircuitOpenError", "timeout", "Timeout", "deadline", "TimeoutExpired", "policy", "Policy",
    "PythonWrapError",
]  # fmt: skip

# name -> {parameter: default} for the parameters whose defaults are frozen.
FROZEN_DEFAULTS = {
    "retry": {"on": Exception, "retry_if": None, "delays": None, "log_values": True},
    "CircuitBreaker": {
        "failure_threshold": 5,
        "recovery_timeout": 30.0,
        "half_open_max_calls": 1,
        "success_threshold": 1,
        "on": Exception,
    },
    "RetryBudget": {"ratio": 0.1, "min_per_second": 10, "window": 10.0},
}

PRESET_DEFAULTS = {
    "http_client": {"timeout_seconds": 10.0, "attempts": 3, "idempotent": True},
    "db_call": {"timeout_seconds": 5.0, "attempts": 3, "breaker": False},
    "third_party_api": {"timeout_seconds": 15.0, "attempts": 4, "period": 1.0},
    "llm_client": {"timeout_seconds": 60.0, "attempts": 4, "max_delay": 60.0},
}

STABLE_EVENTS = [
    "retry.attempt_failed", "retry.succeeded", "retry.gave_up", "retry.budget_exhausted",
    "timeout.expired", "circuit.state_changed", "circuit.rejected",
]  # fmt: skip


@pytest.mark.parametrize("name", STABLE_NAMES)
def test_stable_names_are_exported(name):
    assert name in python_wrap.__all__


@pytest.mark.parametrize(("name", "defaults"), FROZEN_DEFAULTS.items())
def test_frozen_defaults(name, defaults):
    target = getattr(python_wrap, name)
    params = inspect.signature(target).parameters
    for parameter, value in defaults.items():
        assert params[parameter].default == value, (name, parameter)


@pytest.mark.parametrize(("name", "defaults"), PRESET_DEFAULTS.items())
def test_preset_defaults(name, defaults):
    params = inspect.signature(getattr(presets, name)).parameters
    for parameter, value in defaults.items():
        assert params[parameter].default == value, (name, parameter)


def test_role_order_is_frozen():
    assert ROLES == (
        "observe", "validate", "fallback", "cache", "limiter", "bulkhead", "breaker", "retry",
        "timeout", "guard",
    )  # fmt: skip


@pytest.mark.parametrize("event", STABLE_EVENTS)
def test_stable_events_exist(event):
    assert event in EVENT_NAMES


def test_exception_hierarchy_is_frozen():
    assert issubclass(errors.TimeoutExpired, TimeoutError)
    assert issubclass(errors.ValidationError, ValueError)
    assert issubclass(errors.ArgumentTypeError, TypeError)
    for name in errors.__all__:
        assert issubclass(getattr(errors, name), errors.PythonWrapError)
    assert errors.CircuitOpenError("x", retry_after=1.0).retry_after == 1.0
    assert errors.RateLimitExceeded("x", retry_after=2.0).retry_after == 2.0


def test_retry_parameters_stay_keyword_only():
    params = inspect.signature(python_wrap.retry).parameters
    assert params["func"].kind is inspect.Parameter.POSITIONAL_ONLY
    keyword_only = {p for p, v in params.items() if v.kind is inspect.Parameter.KEYWORD_ONLY}
    assert {"max_attempts", "delay", "backoff", "max_delay", "jitter", "max_time"} <= keyword_only


# Storage formats of the shared backends (docs/project/stability.md#storage-formats):
# keys written by one release must be read by the next during a rolling deploy.
VENDOR_DIGEST = "98242f0de98f3332ccf563035651e25696c901eec30632b7f3b471248c62de47"


def test_shared_backend_key_formats_are_frozen():
    from types import SimpleNamespace

    from python_wrap._runtime import name_digest
    from python_wrap.caching import _TAG_PREFIX
    from python_wrap.coordination import RedisLock
    from python_wrap.http import _pause_key
    from python_wrap.idempotency import SqlResultStore
    from python_wrap.shared import RedisBreakerState, RedisRetryBudget
    from python_wrap.stores import KEY_FORMAT

    assert name_digest("vendor") == VENDOR_DIGEST
    breaker = SimpleNamespace(
        name="vendor", failure_threshold=5, window=None, recovery_timeout=30,
        half_open_max_calls=1, success_threshold=1,
    )  # fmt: skip
    head = f"python-wrap:breaker:{{{VENDOR_DIGEST}}}"
    assert RedisBreakerState(None)._args(breaker, "admit", 0, False)[:4] == (
        3, head, head + ":failures", head + ":slots",
    )  # fmt: skip
    assert RedisRetryBudget(None, "vendor").key == f"python-wrap:budget:{{{VENDOR_DIGEST}}}"
    assert RedisLock(None).prefix == "python-wrap:lease:"
    assert _TAG_PREFIX == "python-wrap:tag:"
    assert _pause_key("vendor") == f"python-wrap:http-pause:{VENDOR_DIGEST}"
    assert KEY_FORMAT == "k2:"
    table = SqlResultStore.ddl("postgresql")[0]
    for column in ("idem_key", "status", "owner", "result", "expires_at"):
        assert column in table


_LIVE_TEST_FILES = ("tests/test_redis_backends.py", "tests/test_redis_scripts_live.py")


def _module_lua_scripts() -> list[str]:
    """Names of module-level triple-quoted Lua scripts (``redis.call`` in the body)."""
    import re
    from pathlib import Path

    src = Path(python_wrap.__file__).parent
    pattern = re.compile(r'^([A-Za-z_]\w*) = """(.*?)"""', re.MULTILINE | re.DOTALL)
    names: list[str] = []
    for path in sorted(src.glob("*.py")):
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            if "redis.call(" in match.group(2):
                names.append(match.group(1))
    return names


def test_every_lua_script_has_a_live_test():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    live = "\n".join((root / name).read_text(encoding="utf-8") for name in _LIVE_TEST_FILES)
    scripts = _module_lua_scripts()
    # The known scripts must all be found; a silent miss would hide a new one.
    for known in ("_BREAKER", "_BUDGET", "_WINDOW", "_LEASE", "_LUA_STEP", "_REDIS_ADD"):
        assert known in scripts, known
    missing = [name for name in scripts if not re.search(rf"\b{name}\b", live)]
    assert not missing, f"Lua scripts without a live test: {missing}"


def test_keyed_window_store_key_is_frozen():
    from python_wrap.quotas import RedisWindow

    class _Client:
        def eval(self, *args):
            self.key = args[2]
            return 0

    client = _Client()
    RedisWindow(client, "pw:win", calls=5, period=1).acquire(frozenset({"a", "b"}))
    assert client.key == ("pw:win:75bb2033dc5d38d46d856f13e0fe05fcc2dc000fc4609519abe47786f5ffa438")
