"""D2 acceptance sweep (XAIOS-150): the owner demo command runs S01 to closed and S04 to approved-then-shipped."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_d2_demo_command_runs_s01_and_s04(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, str(HERE / "run_d2_demo.py"), "--keep", str(tmp_path)],
                          check=False, capture_output=True, text=True, encoding="utf-8", timeout=900)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    out = done.stdout
    assert "S01 final case status: closed" in out
    assert "S04 credit approval: pending_approval until credit_manager approved" in out
    assert "shipment released" in out
    assert out.count("OK case=") == 2  # both evidence chains verify
    assert "S01 OK" in out and "S04 OK" in out and "RESULT: OK" in out
