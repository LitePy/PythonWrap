"""Cache and idempotency keys must not depend on the per-process hash seed."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import python_wrap
from python_wrap._runtime import call_key, stable_digest

_SNIPPET = (
    "from python_wrap._runtime import stable_digest, call_key\n"
    "def f(a, b): ...\n"
    "print(stable_digest(({'b': 1, 'a': 2}, {'x', 'y', 'z'}, frozenset({'p', 'q'}))))\n"
    "print(call_key(f, None, ({'b': 1, 'a': 2}, {'x', 'y'}), {}))\n"
)


def _run(seed: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.run(
        [sys.executable, "-c", _SNIPPET], env=env, capture_output=True, text=True, check=True
    ).stdout


def test_same_key_under_different_hash_seeds() -> None:
    assert _run("1") == _run("2") == _run("12345")


def test_dict_order_and_set_order_do_not_matter() -> None:
    assert stable_digest({"a": 1, "b": 2}) == stable_digest({"b": 2, "a": 1})
    assert stable_digest([1, 2]) != stable_digest((1, 2))
    assert stable_digest({1}) != stable_digest([1])


def test_unstable_argument_is_rejected_with_its_name() -> None:
    def f(x: object) -> None: ...

    with pytest.raises(TypeError, match=r"argument 'x'.*key="):
        call_key(f, None, (object(),), {})


# Names whose pickle digest is fixed in the source: each entry is the argument text of a
# name_digest(...) call that is allowed, per module. Caller values must use stable_digest.
# Idempotency keys are the strings call_key returns (already stable), not raw caller values.
_NAME_CALLS = {
    "_runtime.py": {"value: Any"},
    "shared.py": {"name", "breaker.name"},
    "caching.py": {"n", "name"},
    "async_cache.py": {"n", "name"},
    "idempotency.py": {"key", "results.prefix"},
    "quotas.py": {"None"},
    "http.py": {"host"},
}
_BARE_DIGEST = re.compile(r"(?<![\w.])digest\(")
_NAME_DIGEST = re.compile(r"\bname_digest\(([^()]*)\)")


def test_pickle_digest_is_only_called_on_names() -> None:
    src = Path(python_wrap.__file__).parent
    bare = []
    seen: dict[str, set[str]] = {}
    for path in sorted(src.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if _BARE_DIGEST.search(line):
                bare.append(f"{path.name}:{number}: {line.strip()}")
        for match in _NAME_DIGEST.finditer(text):
            seen.setdefault(path.name, set()).add(match[1].strip())
    assert bare == [], "pickle digest called without name_digest"
    for name, args in seen.items():
        assert args <= _NAME_CALLS[name], f"{name}: unexpected name_digest argument {args}"


_WINDOW_SNIPPET = (
    "from python_wrap.quotas import RedisWindow\n"
    "class _Client:\n"
    "    def eval(self, *args):\n"
    "        print(args[2])\n"
    "        return 0\n"
    "RedisWindow(_Client(), 'pw:win', calls=5, period=1).acquire(frozenset({'a', 'b'}))\n"
)

_LLM_SNIPPET = (
    "from python_wrap.llm import Budget\n"
    "budget = Budget(tokens=10, per='key', key=lambda: 'x')\n"
    "print(budget._scope_key((), {}, frozenset({'a', 'b'})))\n"
)


def _run_snippet(snippet: str, seed: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.run(
        [sys.executable, "-c", snippet], env=env, capture_output=True, text=True, check=True
    ).stdout


def test_window_key_is_stable_for_frozenset_across_hash_seeds() -> None:
    outputs = {_run_snippet(_WINDOW_SNIPPET, seed) for seed in ("1", "2", "12345")}
    assert len(outputs) == 1


def test_llm_scope_key_is_stable_across_hash_seeds() -> None:
    outputs = {_run_snippet(_LLM_SNIPPET, seed) for seed in ("1", "2", "12345")}
    assert len(outputs) == 1


def test_unkeyed_window_key_is_unchanged() -> None:
    from python_wrap.quotas import RedisWindow

    class _Client:
        def eval(self, *args: object) -> int:
            self.key = args[2]
            return 0

    client = _Client()
    RedisWindow(client, "pw:win", calls=5, period=1).acquire()
    assert client.key == ("pw:win:9c298d589a2158eb513cb52191144518a2acab2cb0c04f1df14fca0f712fa4a1")


def test_equal_tuples_with_shared_and_distinct_members_hash_alike() -> None:
    shared = ["a"]
    assert stable_digest((shared, shared)) == stable_digest((["a"], ["a"]))
