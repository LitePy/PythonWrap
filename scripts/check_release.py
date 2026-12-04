"""Release metadata checks: changelog shape, version and classifier, stability status.

Usage: python scripts/check_release.py [--tag]

--tag also requires a dated section for the packaged version and an empty *Unreleased* section.
Run it with --tag at tag time.

Stability rule: while stability.md lists a provisional module with a target
version, the classifier must be ``4 - Beta``. Once no provisional rows remain it
must be ``5 - Production/Stable``.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = ROOT / "CHANGELOG.md"
STABILITY = ROOT / "docs" / "project" / "stability.md"
PYPROJECT = ROOT / "pyproject.toml"
INIT = ROOT / "src" / "python_wrap" / "__init__.py"

BETA = "Development Status :: 4 - Beta"
STABLE = "Development Status :: 5 - Production/Stable"
PROVISIONAL_ROW = re.compile(r"^\| `[^|]*\|\s*\d+\.\d+\.\d+\s*\|")


def changelog_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("## ["):
            name = line[4 : line.index("]")]
            current = sections.setdefault(name, [])
        elif current is not None:
            current.append(line)
    return sections


def duplicate_entries(text: str) -> list[str]:
    """Repeated ``###`` headings or bullet entries inside one version section."""
    problems = []
    for version, body in changelog_sections(text).items():
        headings = [line for line in body if line.startswith("### ")]
        entries: list[str] = []
        for line in body:
            if line.startswith("- "):
                entries.append(line[2:].strip())
            elif entries and line.startswith("  ") and line.strip():
                entries[-1] += " " + line.strip()
        for kind, items in (("heading", headings), ("entry", entries)):
            seen: set[str] = set()
            for item in items:
                if item in seen:
                    problems.append(f"[{version}] duplicate {kind}: {item[:70]}")
                seen.add(item)
    return problems


def unreleased_entries(text: str) -> list[str]:
    body = changelog_sections(text).get("Unreleased", [])
    return (
        ["[Unreleased] still has entries; move them under the release version"]
        if any(line.strip() for line in body)
        else []
    )


def tag_changelog_problems(text: str, version: str) -> list[str]:
    problems = unreleased_entries(text)
    heading = re.compile(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", re.MULTILINE)
    if len(heading.findall(text)) != 1:
        problems.append(f"expected one dated changelog heading for [{version}]")
    return problems


def package_version() -> str:
    match = re.search(r'__version__\s*=\s*"([^"]+)"', INIT.read_text(encoding="utf-8"))
    if not match:
        raise SystemExit("no __version__ in src/python_wrap/__init__.py")
    return match.group(1)


def version_and_classifier_problems() -> list[str]:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    problems = []
    if "version" not in project.get("dynamic", []) and project.get("version") != package_version():
        problems.append("pyproject version differs from __version__")
    classifiers = [c for c in project.get("classifiers", []) if c.startswith("Development Status")]
    if len(classifiers) != 1:
        problems.append(f"expected one Development Status classifier, found {len(classifiers)}")
    provisional = sum(
        bool(PROVISIONAL_ROW.match(line))
        for line in STABILITY.read_text(encoding="utf-8").splitlines()
    )
    if provisional and classifiers and classifiers[0] != BETA:
        problems.append(
            f"stability.md lists {provisional} provisional rows, classifier is not Beta"
        )
    if not provisional and classifiers and classifiers[0] != STABLE:
        problems.append("stability.md lists no provisional rows, classifier is not Stable")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--tag", action="store_true", help="check the changelog is ready for this version's tag"
    )
    args = parser.parse_args()
    text = CHANGELOG.read_text(encoding="utf-8")
    problems = duplicate_entries(text) + version_and_classifier_problems()
    if args.tag:
        problems += tag_changelog_problems(text, package_version())
    for problem in problems:
        print(f"FAIL: {problem}")
    if not problems:
        print("release metadata OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
