"""XAIOS-177 (D3-5): the owner's D3 command gives one verdict over S01, S04 and S08.

One test for AC1 (D45). The test needs a recorded demo directory (``--real-run-dir <dir>`` holding ``s01``, ``s04``
and ``s08`` run sets, as ``run_d3_demo.py`` writes them or as assembled from three recorded run sets); without it
the test is skipped (CI always skips). It works on a copy, so the recorded runs are never changed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from run_d3_demo import runset_of

pytestmark = pytest.mark.real_agent

DEMO = Path(__file__).resolve().parent / "run_d3_demo.py"
REPO = Path(__file__).resolve().parents[2]


def _demo(demo_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DEMO), "--from-runs", str(demo_dir)],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip


def test_ac1_demo_prints_three_cases_and_one_verdict(real_run_dir: Path, tmp_path: Path) -> None:
    for key in ("s01", "s04", "s08"):
        shutil.copytree(runset_of(real_run_dir, key), tmp_path / key)  # the demo itself localizes the paths of its own copy

    good = _demo(tmp_path)
    out = good.stdout
    assert good.returncode == 0 and out.strip().splitlines()[-1] == "RESULT: OK", out + good.stderr
    for text in ("== S01: case", "== S04: case", "== S08: case", "quotation", "sales_order", "shipment",
                 "evidence chain: ok", "turns, US$", "demo total"):
        assert text in out, (text, out)

    # Tamper with the copy: S01 claims it stopped before the case was closed -> the verdict must turn.
    path = tmp_path / "s01" / "runset.json"
    runset = json.loads(path.read_text(encoding="utf-8"))
    runset["final_status"] = "open"
    path.write_text(json.dumps(runset), encoding="utf-8")
    bad = _demo(tmp_path)
    last = bad.stdout.strip().splitlines()[-1]
    assert bad.returncode == 1 and last.startswith("RESULT: FAIL"), bad.stdout
    assert "test_ac1_inquiry_to_closed_with_only_approvals_and_customer_input" in last
