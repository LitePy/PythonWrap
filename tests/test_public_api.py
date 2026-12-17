"""The public surface: every name is importable, and v0.1 call forms keep working."""

import inspect
import subprocess
import sys
import warnings
from datetime import timedelta

import pytest

import python_wrap
from python_wrap import decorators

V01_NAMES = [
    "timing", "retry", "memoize", "log_args", "log_return", "validate_args", "cache",
    "once", "deprecate", "check_type", "retry_on_exception", "measure_memory", "profile",
    "rate_limit", "mock_data", "benchmark", "run_in_thread", "no_debug", "transactional",
    "revert_on_failure", "audit", "trace", "timeout",
]  # fmt: skip


def test_all_names_resolve():
    for name in python_wrap.__all__:
        assert hasattr(python_wrap, name), name


@pytest.mark.parametrize("name", V01_NAMES)
def test_v01_names_still_importable(name):
    assert hasattr(python_wrap, name)
    assert getattr(decorators, name) is getattr(python_wrap, name)


def test_v01_readme_forms(fake_clock):
    calls = []

    @python_wrap.retry(max_attempts=3, delay=1.0)
    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ValueError
        return "ok"

    assert flaky() == "ok"
    assert python_wrap.retry(lambda: 5, max_attempts=2, delay=0)() == 5
    assert python_wrap.timing(lambda: 1)() == 1
    assert python_wrap.memoize(lambda n: n * 2)(4) == 8
    assert python_wrap.cache(timedelta(minutes=5))(lambda: 3)() == 3
    assert python_wrap.timeout(5)(lambda: 4)() == 4

    with pytest.raises(ValueError):
        python_wrap.validate_args(x=lambda x: x > 0)(lambda x: x)(-1)
    with pytest.raises(TypeError):
        python_wrap.check_type(name=str)(lambda name: name)(1)


def test_decorators_preserve_metadata_and_async_nature():
    async def coro(x: int) -> int:
        return x

    for deco in (python_wrap.timing, python_wrap.memoize, python_wrap.retry, python_wrap.once):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            wrapped = deco(coro)
        assert inspect.iscoroutinefunction(wrapped), deco
        assert wrapped.__name__ == "coro"
        assert inspect.signature(wrapped) == inspect.signature(coro)


def test_removed_llm_and_agent_names_require_submodule_imports():
    from python_wrap.agents import RunGuard
    from python_wrap.llm import Budget

    assert Budget.__module__ == "python_wrap.llm"
    assert RunGuard.__module__ == "python_wrap.agents"
    for name in ("Budget", "RunGuard", "guard_openai", "fake_llm", "traced_llm"):
        assert name not in dir(python_wrap)
        with pytest.raises(AttributeError):
            getattr(python_wrap, name)
    assert python_wrap.mcp_guard.__module__ == "python_wrap.mcp_guard"


def test_lazy_imports_defer_submodules_and_cache_in_globals():
    code = (
        "import sys, python_wrap\n"
        "for mod in (\n"
        "    'python_wrap.retry',\n"
        "    'python_wrap.timing',\n"
        "    'python_wrap.circuit',\n"
        "    'python_wrap.mcp_guard',\n"
        "):\n"
        "    assert mod not in sys.modules, f'{mod} was eagerly imported'\n"
        "assert 'retry' not in python_wrap.__dict__\n"
        "fn = python_wrap.retry\n"
        "assert callable(fn)\n"
        "assert 'python_wrap.retry' in sys.modules\n"
        "assert python_wrap.__dict__['retry'] is fn\n"
        "assert 'python_wrap.timing' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_submodule_import_does_not_shadow_lazy_symbol():
    code = (
        "from python_wrap.retry import RetryBudget\n"
        "import python_wrap\n"
        "assert callable(python_wrap.retry)\n"
        "assert RetryBudget is python_wrap.RetryBudget\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_dir_lists_all_exports_and_unknown_attr_raises():
    names = dir(python_wrap)
    assert names == sorted(names)
    assert set(python_wrap.__all__) <= set(names)
    assert set(python_wrap.__all__) == set(python_wrap._LAZY_IMPORTS) | {"__version__", "disabled"}
    unknown = "no_such_symbol_xyz"
    with pytest.raises(AttributeError, match=f"has no attribute '{unknown}'"):
        getattr(python_wrap, unknown)
