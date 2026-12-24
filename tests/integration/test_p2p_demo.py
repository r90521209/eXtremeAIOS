"""P-A acceptance sweep (XAIOS-187): the owner demo command runs P01 to closed and P12 to the fraud stop."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_p2p_demo_command_runs_p01_and_p12(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, str(HERE / "run_p2p_demo.py"), "--keep", str(tmp_path)],
                          check=False, capture_output=True, text=True, encoding="utf-8", timeout=900)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert "RESULT: OK" in done.stdout
