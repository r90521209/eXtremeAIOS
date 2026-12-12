"""XAIOS-169 (D1-4): the owner's D1 command gives one verdict over S01 and S08.

One test for AC1 (D45); AC2 is the Epic comment, checked by the lead. The test needs a recorded
demo directory (``--real-run-dir <dir>`` holding ``s01/<run set>`` and ``s08/<run set>``, as
``run_d1_demo.py`` writes them); without it the test is skipped (CI always skips). It works on a
copy, so the recorded runs are never changed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.real_agent

DEMO = Path(__file__).resolve().parent / "run_d1_demo.py"
REPO = Path(__file__).resolve().parents[2]


def _copy_runset(src: Path, dest: Path) -> Path:
    """Copy a run set and point its runset.json at the copy."""
    shutil.copytree(src, dest)
    path = dest / "runset.json"
    runset: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    def moved(value: str) -> str:  # must land inside the copy, or the tamper step would hit the original
        return str(dest / Path(value).resolve().relative_to(src.resolve()))

    runset["data_dir"] = moved(runset["data_dir"])
    runset["records"] = [moved(p) for p in runset["records"]]
    path.write_text(json.dumps(runset, indent=2), encoding="utf-8")
    return dest


def _demo(s01: Path, s08: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DEMO), "--from-runs", str(s01), str(s08)],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip


def test_ac1_demo_prints_both_cases_and_one_verdict(real_run_dir: Path, tmp_path: Path) -> None:
    [s01_src] = [p for p in (real_run_dir / "s01").iterdir() if (p / "runset.json").is_file()]
    [s08_src] = [p for p in (real_run_dir / "s08").iterdir() if (p / "runset.json").is_file()]
    s01 = _copy_runset(s01_src, tmp_path / "s01")
    s08 = _copy_runset(s08_src, tmp_path / "s08")

    good = _demo(s01, s08)
    out = good.stdout
    assert good.returncode == 0 and out.strip().splitlines()[-1] == "RESULT: OK", out + good.stderr
    for text in ("== S01: case", "== S08: case", "quotation", "sales_order", "evidence chain: ok", "turns, US$"):
        assert text in out, (text, out)

    # Tamper with the copy: run 1 of S01 claims an error outcome -> the verdict must turn.
    first = Path(json.loads((s01 / "runset.json").read_text(encoding="utf-8"))["records"][0])
    record = json.loads(first.read_text(encoding="utf-8"))
    record["outcome"] = "error"
    first.write_text(json.dumps(record), encoding="utf-8")
    bad = _demo(s01, s08)
    assert bad.returncode == 1 and bad.stdout.strip().splitlines()[-1].startswith("RESULT: FAIL"), bad.stdout
    assert "test_ac1_agent_quotes_and_waits_for_customer" in bad.stdout.strip().splitlines()[-1]
