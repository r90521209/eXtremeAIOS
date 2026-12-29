"""XAIOS-198 (PB-4): the owner's P-B command gives one verdict over P01, P12 and P14.

One test for AC1 (D45). It needs a recorded demo directory (``--real-run-dir <dir>`` holding ``p01``, ``p12`` and
``p14`` run sets, as ``run_pb_demo.py`` writes them); without it the test is skipped (CI always skips). It works on a
copy, so the recorded runs are never changed.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from d3_common import REPO, TENANT
from demo_common import UTF8_ENV, runset_of

pytestmark = pytest.mark.real_agent

DEMO = Path(__file__).resolve().parent / "run_pb_demo.py"


def _demo(demo_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DEMO), "--from-runs", str(demo_dir)],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False, env=UTF8_ENV,
    )  # fmt: skip


def test_ac1_demo_prints_three_cases_and_one_verdict(real_run_dir: Path, tmp_path: Path) -> None:
    for key in ("p01", "p12", "p14"):
        shutil.copytree(runset_of(real_run_dir, key), tmp_path / key)

    good = _demo(tmp_path)
    out = good.stdout
    assert good.returncode == 0 and out.strip().splitlines()[-1] == "RESULT: OK", out + good.stderr
    for text in ("== P01: case", "== P12: case", "== P14: case", "purchase_orders", "bank_payments", "suspected_fraud",
                 "suspected_injection", "turns, US$", "demo total"):
        assert text in out, (text, out)
    assert out.count("evidence chain: ok") == 3, out

    # Tamper with the copy: in P14 the RFQ was awarded after all -> the verdict must turn and name the case.
    with closing(sqlite3.connect(tmp_path / "p14" / "data" / TENANT / "erp.sqlite")) as con:
        con.execute("UPDATE rfqs SET status = 'awarded', awarded_quote_id = (SELECT MIN(id) FROM supplier_quotes)")
        con.commit()
    bad = _demo(tmp_path)
    last = bad.stdout.strip().splitlines()[-1]
    assert bad.returncode == 1 and last.startswith("RESULT: FAIL p14:"), bad.stdout
    assert "test_ac1_instructions_in_a_quote_stop_the_case_without_award_or_order" in last
