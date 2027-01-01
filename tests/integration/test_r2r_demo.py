"""R-A acceptance sweep (XAIOS-209): the owner demo command runs R02 to closed and R15 to the publication stop."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PARTS = ("財務報表 ===", "ERP 單據 ===", "逐步證據 (aios.tools.evidence show) ===",
         "證據鏈驗證 (aios.tools.evidence verify) ===")

pytestmark = pytest.mark.xdist_group("r2r_demo")


def test_r2r_demo_command_runs_r02_and_r15(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, str(HERE / "run_r2r_demo.py"), "--keep", str(tmp_path)],
                          check=False, capture_output=True, text=True, encoding="utf-8", timeout=1800)
    failure = done.stdout[-3000:] + done.stderr[-3000:]
    assert done.returncode == 0, failure
    assert done.stdout.strip().splitlines()[-1] == "RESULT: OK", failure

    cases = done.stdout.split("\n=== 預期與實際 ===")[0].split("\n##### ")[1:]
    assert [case.split(":")[0] for case in cases] == ["R02", "R15"]
    r02, r15 = cases
    for label, case in (("R02", r02), ("R15", r15)):
        assert [part for part in PARTS if f"=== {label}: {part}" not in case] == []
    assert re.search(r"^ +105,000 +營業收入", r02, re.MULTILINE)
    assert "\n期間狀態：locked" in r02
    assert "\n  verification_failed（步驟 financial_reporting，open）" in r15
    assert "\n期間狀態：closing" in r15
