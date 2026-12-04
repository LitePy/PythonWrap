"""Release metadata: changelog shape, version and classifier, provisional docstrings."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVISIONAL_MODULES = ["shared", "coordination", "quotas", "stores", "http", "celery"]


def _load_check_release():
    spec = importlib.util.spec_from_file_location(
        "check_release", ROOT / "scripts" / "check_release.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_release = _load_check_release()


def test_changelog_has_no_duplicate_entries() -> None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert check_release.duplicate_entries(text) == []


def test_duplicate_check_detects_repeated_entry() -> None:
    text = "## [1.0.0]\n\n### Added\n\n- same entry\n\n### Added\n\n- same entry\n"
    problems = check_release.duplicate_entries(text)
    assert any("duplicate heading" in p for p in problems)
    assert any("duplicate entry" in p for p in problems)


def test_version_and_classifier_are_consistent() -> None:
    assert check_release.version_and_classifier_problems() == []


def test_tag_requires_dated_notes_for_the_packaged_version() -> None:
    text = "## [Unreleased]\n\n## [0.5.0b1] - 2026-12-04\n\n- New defaults\n"
    assert check_release.tag_changelog_problems(text, "0.5.0b1") == []
    assert check_release.tag_changelog_problems(text, "0.5.0")


def test_provisional_modules_say_so_in_docstring() -> None:
    for name in PROVISIONAL_MODULES:
        source = (ROOT / "src" / "python_wrap" / f"{name}.py").read_text(encoding="utf-8")
        doc = ast.get_docstring(ast.parse(source)) or ""
        assert "Provisional:" in doc, f"{name}.py docstring lacks a Provisional line"
