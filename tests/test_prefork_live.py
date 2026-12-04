"""Run the prefork worker check in a fresh interpreter: a watch started before fork lives on."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prefork_check.py"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")
def test_prefork_workers_apply_watch_change_within_two_intervals():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"failures": []' in result.stdout, result.stdout
