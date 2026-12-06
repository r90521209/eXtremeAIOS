"""Shared fixtures for the unit tests."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo_copy(tmp_path: Path) -> Path:
    """A copy of the files the config validator reads, in a temporary directory.

    Contains config/, contracts/, .claude/, assurance/, .mcp.json, services/ and the current
    scripts/validate_config.py. Tests may change the copy freely; the repository is never touched.
    """
    root = tmp_path / "repo"
    root.mkdir()
    ignore = shutil.ignore_patterns("__pycache__", "worktrees")
    for name in ("config", "contracts", ".claude", "assurance", "services"):
        shutil.copytree(REPO / name, root / name, ignore=ignore)
    shutil.copy(REPO / ".mcp.json", root / ".mcp.json")
    (root / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "validate_config.py", root / "scripts" / "validate_config.py")
    return root


@pytest.fixture
def evidence_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Run context for evidence tests: tenant t-test, data root in tmp_path; yields the tenant dir."""
    from aios.common import context

    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-1")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path / "t-test"
    context._reset_for_tests()
