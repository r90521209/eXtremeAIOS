"""The race-sensitive test set cannot shrink silently (XAIOS-104).

conftest.py marks tests (file locks, spool, multi-process append, tracker atomicity, worker
helpers) with ``race_sensitive`` and an xdist group, so parallel CI runs keep them on one worker.
If the patterns are removed, emptied, or tests are renamed out of the set, these checks fail.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# Floors measured at the XAIOS-104 branch point (main 5e51b86). Raising them is fine; lowering
# them needs a reviewed reason. Keyed by the substring of the node id.
MIN_COUNTS = {
    "filelock": 47,
    "evidence_spool": 130,
    "test_tracker_local_atomicity": 11,
    "test_two_processes_append_1000_each": 1,
    "test_four_processes_300_each": 1,
    "test_process_killed_midwrite_flagged_and_append_refuses": 1,
    "test_two_processes_only_one_wins": 1,
    "test_concurrent_same_transaction_writes_once": 1,
}
MIN_TOTAL = 193
REQUIRED_PATTERNS = (
    "filelock",
    "evidence_spool",
    "evidence_workers",
    "spool_workers",
    "gateway_workers",
    "test_tracker_local_atomicity",
    "test_two_processes_append_1000_each",
)


def _root_conftest():
    """The repository's root conftest.py (``import conftest`` would find tests/unit/conftest.py)."""
    spec = importlib.util.spec_from_file_location("_root_conftest_xaios104", REPO / "conftest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def marked_ids() -> list[str]:
    """Node ids selected by ``-m race_sensitive`` in a fresh collection of unit + contract."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/unit", "tests/contract", "--collect-only", "-q",
         "-m", "race_sensitive", "-p", "no:cacheprovider", "-p", "no:randomly"],
        cwd=REPO, capture_output=True, text=True, check=False, timeout=300,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line.startswith("tests/")]


def test_every_required_pattern_is_registered():
    root_conftest = _root_conftest()

    for pattern in REQUIRED_PATTERNS:
        assert pattern in root_conftest.RACE_PATTERNS, f"pattern {pattern!r} was removed from conftest.RACE_PATTERNS"


def test_marked_set_does_not_shrink(marked_ids):
    assert len(marked_ids) >= MIN_TOTAL, f"only {len(marked_ids)} race_sensitive tests, floor is {MIN_TOTAL}"
    for pattern, floor in MIN_COUNTS.items():
        found = sum(1 for node in marked_ids if pattern in node)
        assert found >= floor, f"{pattern!r}: {found} marked tests, floor is {floor}"


def test_is_race_sensitive_matches_the_patterns():
    root_conftest = _root_conftest()

    assert root_conftest.is_race_sensitive("tests/unit/test_filelock.py::test_x")
    assert root_conftest.is_race_sensitive("tests/unit/test_evidence_chain.py::test_two_processes_append_1000_each")
    assert not root_conftest.is_race_sensitive("tests/unit/test_ids.py::test_ulid")
