"""XAIOS-170: tests marked ``real_agent`` skip unless AIOS_REAL_RUN_DIR names a recorded run."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_real_agent_marker_skips_without_recorded_run(tmp_path: Path) -> None:
    (tmp_path / "test_tiny.py").write_text(
        "import pytest\n\n@pytest.mark.real_agent\ndef test_needs_real():\n    assert False\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.pop("AIOS_REAL_RUN_DIR", None)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider",
         "-rs", "--strict-markers", str(tmp_path / "test_tiny.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=120, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 skipped" in proc.stdout
    assert "needs a recorded real run" in proc.stdout
