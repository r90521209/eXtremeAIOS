"""The refactored scripts/validate_config.py prints exactly what the original printed.

tests/unit/legacy/validate_config_legacy.py is the original script, byte for byte, frozen at
the XAIOS-25 baseline commit 4c626fbd28f2b14108bd8a5a8d1cbe93252d79b1. Both scripts run as
subprocesses in a temporary copy of the repository (the legacy copy sits next to the new shell
in scripts/, so its ROOT is the copy) and their stdout bytes and exit codes must be equal.

If a later Story changes a validation rule on purpose, it cites the decision number in
docs/decisions.md and edits or deletes this test.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

LEGACY = Path(__file__).resolve().parent / "legacy" / "validate_config_legacy.py"
TENANT = "demo-tw-mfg"


def _run(script: Path, *args: str) -> tuple[int, bytes]:
    proc = subprocess.run(
        [sys.executable, "-I", str(script), *args],
        cwd=script.parents[1],
        capture_output=True,
        timeout=180,
        check=False,
    )
    return proc.returncode, proc.stdout


def _compare(root: Path, *args: str) -> tuple[int, bytes]:
    new = _run(root / "scripts" / "validate_config.py", *args)
    old = _run(root / "scripts" / "validate_config_legacy.py", *args)
    assert new == old
    return new


@pytest.fixture
def both(repo_copy: Path) -> Path:
    shutil.copy(LEGACY, repo_copy / "scripts" / "validate_config_legacy.py")
    return repo_copy


@pytest.mark.parametrize("args", [(), ("--tenant", TENANT)])
def test_clean_config_output_is_byte_identical(both: Path, args: tuple[str, ...]) -> None:
    code, out = _compare(both, *args)
    assert code == 0
    assert b"0 error(s)" in out


@pytest.mark.parametrize("args", [(), ("--tenant", TENANT)])
def test_broken_config_output_is_byte_identical(both: Path, args: tuple[str, ...]) -> None:
    path = both / "config" / "processes" / "o2c" / "process.yaml"
    text = path.read_text(encoding="utf-8")
    assert "actions: [quote.issue, message.send]" in text
    path.write_text(text.replace("actions: [quote.issue, message.send]", "actions: [no.such.action]", 1), encoding="utf-8", newline="")
    code, out = _compare(both, *args)
    assert code == 1
    assert b"ERROR " in out and b"unknown action 'no.such.action'" in out
