"""Tests for the repository's pre-commit hook definitions."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_FILE = REPO_ROOT / ".pre-commit-hooks.yaml"


def _load_hooks() -> list[dict[str, Any]]:
    text = HOOKS_FILE.read_text(encoding="utf-8")
    try:
        import yaml
    except ImportError:
        return _parse_simple_yaml_list(text)
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, list)
    return loaded


def _parse_simple_yaml_list(text: str) -> list[dict[str, Any]]:
    """Minimal fallback parser for flat pre-commit hook manifests when PyYAML is absent."""
    hooks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    multiline_key: str | None = None
    multiline_parts: list[str] = []

    def _flush_multiline() -> None:
        nonlocal multiline_key, multiline_parts
        if current is not None and multiline_key is not None:
            current[multiline_key] = " ".join(multiline_parts).strip()
        multiline_key = None
        multiline_parts = []

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if multiline_key is not None and raw_line.startswith("    "):
            multiline_parts.append(raw_line.strip())
            continue
        _flush_multiline()
        if raw_line.startswith("- "):
            current = {}
            hooks.append(current)
            line = raw_line[2:]
        else:
            assert current is not None
            line = raw_line.strip()
        key, _, raw_value = line.partition(":")
        key = key.strip()
        value = raw_value.strip()
        if value in {">-", ">", "|-", "|"}:
            multiline_key = key
            multiline_parts = []
        elif value == "true":
            current[key] = True
        elif value == "false":
            current[key] = False
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            current[key] = [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
        else:
            current[key] = value.strip("'\"")

    _flush_multiline()
    return hooks


def _entry_command(hook: dict[str, Any], *extra_args: str) -> list[str]:
    tokens = shlex.split(hook["entry"])
    assert tokens[0] == "python"
    return [sys.executable, *tokens[1:], *extra_args]


@pytest.fixture
def sample_module_dir(tmp_path: Path) -> Path:
    module_path = tmp_path / "sample_resilience.py"
    module_path.write_text(
        "\n".join(
            [
                "from python_wrap import RetryBudget, policy, retry, timeout",
                "",
                "clean_policy = policy(",
                "    name='clean_policy',",
                "    timeout=timeout(2),",
                "    retry=retry(",
                "        max_attempts=3,",
                "        max_time=30,",
                "        on=ConnectionError,",
                "        budget=RetryBudget(),",
                "        backoff=2,",
                "        jitter='full',",
                "    ),",
                ")",
                "",
                "broken_policy = policy(",
                "    name='broken_policy',",
                "    retry=retry(max_attempts=None, on=ConnectionError),",
                ")",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_precommit_hooks_manifest_exists_and_is_valid() -> None:
    assert HOOKS_FILE.is_file(), ".pre-commit-hooks.yaml must exist at the repo root"
    hooks = _load_hooks()
    assert hooks, ".pre-commit-hooks.yaml must define at least one hook"

    by_id: dict[str, dict[str, Any]] = {}
    for hook in hooks:
        for required in ("id", "name", "description", "entry", "language", "pass_filenames"):
            assert required in hook, f"hook missing required field {required!r}: {hook}"
        assert isinstance(hook["id"], str) and hook["id"]
        assert isinstance(hook["name"], str) and hook["name"]
        assert isinstance(hook["description"], str) and hook["description"]
        assert isinstance(hook["entry"], str) and hook["entry"].startswith(
            "python -m python_wrap doctor"
        )
        assert hook["language"] == "python"
        assert hook["pass_filenames"] is False
        assert hook.get("types") == ["python"]
        assert hook["id"] not in by_id, f"duplicate hook id {hook['id']!r}"
        by_id[hook["id"]] = hook

    assert set(by_id) >= {"python-wrap-doctor", "python-wrap-doctor-sarif"}
    assert by_id["python-wrap-doctor"]["entry"] == "python -m python_wrap doctor"
    assert (
        by_id["python-wrap-doctor-sarif"]["entry"] == "python -m python_wrap doctor --format sarif"
    )


def test_precommit_doctor_hook_entry_clean_and_error(sample_module_dir: Path) -> None:
    hooks = {hook["id"]: hook for hook in _load_hooks()}
    hook = hooks["python-wrap-doctor"]

    clean = subprocess.run(
        _entry_command(hook, "sample_resilience:clean_policy"),
        cwd=sample_module_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean.returncode == 0, clean.stderr
    assert "clean_policy:" in clean.stdout
    assert "no findings" in clean.stdout

    broken = subprocess.run(
        _entry_command(hook, "sample_resilience:broken_policy"),
        cwd=sample_module_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert broken.returncode != 0
    assert "PW001" in broken.stdout


def test_precommit_doctor_sarif_hook_entry_outputs_sarif_210(sample_module_dir: Path) -> None:
    hooks = {hook["id"]: hook for hook in _load_hooks()}
    hook = hooks["python-wrap-doctor-sarif"]

    clean = subprocess.run(
        _entry_command(hook, "sample_resilience:clean_policy"),
        cwd=sample_module_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean.returncode == 0, clean.stderr
    clean_sarif = json.loads(clean.stdout)
    assert clean_sarif["version"] == "2.1.0"
    assert clean_sarif["$schema"].endswith("sarif-2.1.0.json")
    assert clean_sarif["runs"][0]["tool"]["driver"]["name"] == "python-wrap"
    assert clean_sarif["runs"][0]["results"] == []

    broken = subprocess.run(
        _entry_command(hook, "sample_resilience:broken_policy"),
        cwd=sample_module_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert broken.returncode != 0
    broken_sarif = json.loads(broken.stdout)
    assert broken_sarif["version"] == "2.1.0"
    assert broken_sarif["$schema"].endswith("sarif-2.1.0.json")
    results = broken_sarif["runs"][0]["results"]
    assert any(r["ruleId"] == "PW001" and r["level"] == "error" for r in results)
