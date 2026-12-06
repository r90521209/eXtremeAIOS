"""Shared fixtures for the unit tests."""

from __future__ import annotations

import shutil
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
