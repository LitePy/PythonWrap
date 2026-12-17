"""Tests for declarative TOML and environment policy loaders on PolicyRegistry."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import Any

import pytest

from python_wrap.circuit import CircuitBreaker
from python_wrap.errors import CircuitOpenError
from python_wrap.policies import PolicyRegistry, _coerce_env_value
from python_wrap.policy import Policy


def test_load_from_toml_standalone_file(tmp_path: Path) -> None:
    toml_path = tmp_path / "policies.toml"
    toml_path.write_text(
        """
[payments.retry]
max_attempts = 3
delay = 0
on = ["builtins.ConnectionError"]

[payments.breaker]
failure_threshold = 2
recovery_timeout = 30.0

[search.timeout]
seconds = 2.5
""".strip(),
        encoding="utf-8",
    )

    registry = PolicyRegistry()
    loaded = registry.load_from_toml(toml_path, section=())

    assert set(loaded) == {"payments", "search"}
    assert all(isinstance(p, Policy) for p in loaded.values())
    assert registry.describe("payments")["payments"]["order"] == ("breaker", "retry")
    assert registry.describe("search")["search"]["order"] == ("timeout",)

    attempts = 0

    @registry.resilient("payments")
    def charge() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ConnectionError("transient")
        return "charged"

    assert charge() == "charged"
    assert attempts == 3


def test_load_from_toml_pyproject_default_section(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[project]
name = "demo"

[tool.python-wrap.policies.billing.retry]
max_attempts = 2
delay = 0
on = ["builtins.TimeoutError"]

[tool.python-wrap.policies.billing.breaker]
failure_threshold = 1
on = ["builtins.TimeoutError"]
""".strip(),
        encoding="utf-8",
    )

    registry = PolicyRegistry()
    loaded = registry.load_from_toml(pyproject)

    assert set(loaded) == {"billing"}
    assert isinstance(loaded["billing"], Policy)

    calls = 0

    @registry.resilient("billing")
    def bill() -> None:
        nonlocal calls
        calls += 1
        raise TimeoutError("slow")

    with pytest.raises(TimeoutError):
        bill()
    assert calls == 2
    with pytest.raises(CircuitOpenError):
        bill()


def test_load_from_toml_missing_section_strict_vs_non_strict(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "demo"\n', encoding="utf-8")

    registry = PolicyRegistry()
    with pytest.raises(KeyError, match=r"tool\.python-wrap\.policies"):
        registry.load_from_toml(pyproject, strict=True)

    assert registry.load_from_toml(pyproject, strict=False) == {}
    assert registry.describe() == {}


def test_load_from_toml_non_mapping_section_raises(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[tool.python-wrap]\npolicies = "invalid"\n', encoding="utf-8")

    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="must be a mapping"):
        registry.load_from_toml(pyproject)


def test_load_from_toml_python310_missing_tomli_raises_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path = tmp_path / "policies.toml"
    toml_path.write_text("[svc.timeout]\nseconds = 1\n", encoding="utf-8")

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "tomli":
            raise ImportError("No module named 'tomli'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(sys, "version_info", (3, 10, 12, "final", 0))
    monkeypatch.delitem(sys.modules, "tomli", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(RuntimeError, match="tomli"):
        PolicyRegistry().load_from_toml(toml_path, section=())


def test_coerce_env_value_scalars_and_json() -> None:
    assert _coerce_env_value("5") == 5
    assert isinstance(_coerce_env_value("5"), int)
    assert _coerce_env_value("-3") == -3
    assert _coerce_env_value("10.5") == 10.5
    assert isinstance(_coerce_env_value("10.5"), float)
    assert _coerce_env_value("true") is True
    assert _coerce_env_value("FALSE") is False
    assert _coerce_env_value("null") is None
    assert _coerce_env_value("None") is None
    assert _coerce_env_value('["builtins.ConnectionError", "builtins.TimeoutError"]') == [
        "builtins.ConnectionError",
        "builtins.TimeoutError",
    ]
    assert _coerce_env_value('{"max_attempts": 4}') == {"max_attempts": 4}
    assert _coerce_env_value("db_transient") == "db_transient"
    # Non-finite float spellings stay strings rather than turning into NaN/Inf.
    assert _coerce_env_value("nan") == "nan"
    assert _coerce_env_value("inf") == "inf"
    assert _coerce_env_value("-inf") == "-inf"


def test_load_from_env_coercion_and_unrelated_vars() -> None:
    environ = {
        "PATH": "/usr/bin",
        "UNRELATED_VAR": "ignored",
        "OTHER_PAYMENTS__RETRY__MAX_ATTEMPTS": "99",
        "PW_PAYMENTS__RETRY__MAX_ATTEMPTS": "4",
        "PW_PAYMENTS__RETRY__DELAY": "0",
        "PW_PAYMENTS__RETRY__LOG_EXC_INFO": "true",
        "PW_PAYMENTS__RETRY__LOG_VALUES": "false",
        "PW_PAYMENTS__RETRY__MAX_DELAY": "none",
        "PW_PAYMENTS__RETRY__ON": '["builtins.ConnectionError", "builtins.TimeoutError"]',
        "PW_PAYMENTS__TIMEOUT__SECONDS": "10.5",
        "PW_PAYMENTS__BREAKER__FAILURE_THRESHOLD": "3",
        "PW_PAYMENTS__BREAKER__RECOVERY_TIMEOUT": "15.0",
    }

    registry = PolicyRegistry()
    loaded = registry.load_from_env(environ=environ)

    assert set(loaded) == {"payments"}
    assert isinstance(loaded["payments"], Policy)
    assert registry.describe("payments")["payments"]["order"] == ("breaker", "retry", "timeout")
    assert registry._settings["payments"]["retry"] == {
        "max_attempts": 4,
        "delay": 0,
        "log_exc_info": True,
        "log_values": False,
        "max_delay": None,
        "on": ["builtins.ConnectionError", "builtins.TimeoutError"],
    }
    assert registry._settings["payments"]["timeout"] == {"seconds": 10.5}

    breaker = loaded["payments"]._roles["breaker"][0]
    assert isinstance(breaker, CircuitBreaker)
    assert breaker.failure_threshold == 3
    assert breaker.recovery_timeout == 15.0

    attempts = 0

    @registry.resilient("payments")
    def call() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise ConnectionError("flaky")
        return "ok"

    assert call() == "ok"
    assert attempts == 4


def test_load_from_env_overrides_base_mapping_without_mutating_base() -> None:
    base: dict[str, Any] = {
        "payments": {
            "retry": {"max_attempts": 2, "delay": 0, "on": ["builtins.ValueError"]},
            "breaker": {"failure_threshold": 5},
            "timeout": {"seconds": 3.0},
        },
        "catalog": {
            "retry": {"max_attempts": 2, "delay": 0},
        },
    }
    environ = {
        "PW_PAYMENTS__RETRY__MAX_ATTEMPTS": "4",
        "PW_PAYMENTS__TIMEOUT": "null",
        "PW_BREAKER_ONLY__BREAKER__FAILURE_THRESHOLD": "1",
    }

    registry = PolicyRegistry()
    loaded = registry.load_from_env(environ=environ, base=base)

    # Base mapping must remain untouched.
    assert base["payments"]["retry"]["max_attempts"] == 2
    assert base["payments"]["timeout"] == {"seconds": 3.0}
    assert "breaker_only" not in base

    assert set(loaded) == {"payments", "catalog", "breaker_only"}
    # Timeout was disabled via null override; retry and breaker remain.
    assert registry.describe("payments")["payments"]["order"] == ("breaker", "retry")

    attempts = 0

    @registry.resilient("payments")
    def pay() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise ValueError("retryable")
        return "paid"

    assert pay() == "paid"
    assert attempts == 4


def test_load_from_env_reads_os_environ_and_validates_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUSTOM_SVC__RETRY__MAX_ATTEMPTS", "3")
    monkeypatch.setenv("CUSTOM_SVC__RETRY__DELAY", "0")

    registry = PolicyRegistry()
    loaded = registry.load_from_env(prefix="CUSTOM_")
    assert set(loaded) == {"svc"}

    calls = 0

    @registry.resilient("svc")
    def work() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("boom")
        return "done"

    assert work() == "done"
    assert calls == 3

    with pytest.raises(ValueError, match="non-empty"):
        registry.load_from_env(prefix="")

    with pytest.raises(ValueError, match="invalid policy environment variable"):
        registry.load_from_env(environ={"PW_": "1"})

    with pytest.raises(ValueError, match="invalid policy environment variable"):
        registry.load_from_env(environ={"PW_SVC__": "1"})
