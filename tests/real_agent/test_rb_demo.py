"""XAIOS-367 (RB-4): the owner's R-B command runs R02, R15 and R06 and gives one verdict.

One test per acceptance criterion (D45), run with ``--real-run-dir <demo directory>`` (``r02``, ``r15`` and ``r06`` run
sets, as ``run_rb_demo.py`` writes them); without it they are skipped (CI always skips). AC1 and AC2 start the command
themselves with the scripted claude, a temporary runs root and a temporary ledger, so no model is called. AC3 works on
copies of the demo directory; AC4 compares ``backlog/STATUS.md`` with its records and the R-B ledger.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from d3_common import REPO, TENANT, erp_query
from demo_common import UTF8_ENV, load, runset_of
from pb_checks import STATUS_MD
from run_r02_rb import DEFAULT_LEDGER, approval_item

pytestmark = pytest.mark.real_agent

HERE = Path(__file__).resolve().parent
DEMO, FAKE = HERE / "run_rb_demo.py", HERE / "fake_r2r_claude.py"
CASES = ("r02", "r15", "r06")
NAME = "AC runner"
BASH_LINE = "  bash:       "
TIMEOUT_SECONDS = 20 * 60


def _command(work: Path, *extra: str) -> list[str]:
    """The demo with the scripted claude; nothing it writes leaves ``work``."""
    return [sys.executable, str(DEMO), "--claude", str(FAKE), "--runs-root", str(work / "runs"),
            "--ledger", str(work / "ledger.jsonl"), *extra]  # fmt: skip


def _demo(work: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(_command(work, *extra), cwd=REPO, capture_output=True, text=True, encoding="utf-8",
                          check=False, env=UTF8_ENV, timeout=TIMEOUT_SECONDS)  # fmt: skip


def _last(out: str) -> str:
    return out.strip().splitlines()[-1]


def _sets(work: Path) -> dict[str, tuple[Path, dict[str, Any], list[dict[str, Any]]]]:
    [demo] = (work / "runs").iterdir()
    return {key: (path := runset_of(demo, key), *load(path)) for key in CASES}


@pytest.fixture(scope="module")
def acted(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """One ``--act-as`` run of the command: (its directory, its output)."""
    work = tmp_path_factory.mktemp("acted")
    done = _demo(work, "--act-as", NAME)
    assert done.returncode == 0 and _last(done.stdout) == "RESULT: OK", done.stdout + done.stderr
    return work, done.stdout


def test_ac1_one_command_runs_r02_then_r15_then_r06(real_run_dir: Path, acted: tuple[Path, str]) -> None:
    work, out = acted
    starts = [out.index(f"##### {key.upper()}") for key in CASES]
    assert starts == sorted(starts), out
    sets = _sets(work)
    case_ids = [sets[key][1]["case_id"] for key in CASES]
    assert len(set(case_ids)) == 3 and [sets[key][1]["scenario"] for key in CASES] == list(CASES), case_ids

    ledger = [json.loads(x) for x in (work / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert list(dict.fromkeys(x["case_id"] for x in ledger)) == case_ids, ledger  # one case at a time, in order
    # Only the dispatcher started agents: every paid run is one of its records, each woken by it.
    records = [r for key in CASES for r in sets[key][2]]
    assert sorted(x["run_id"] for x in ledger) == sorted(r["run_id"] for r in records), (ledger, records)
    for key in CASES:
        _, runset, recs = sets[key]
        log = [json.loads(x) for x in Path(runset["dispatcher_log"]).read_text(encoding="utf-8").splitlines()]
        assert recs and sorted(x["reason"] for x in log if x["woken"]) == sorted(r["wake_reason"] for r in recs), key


def _undone(line: str) -> bool:
    """Is the step of a printed bash line still to be done? Read from the run set the line names."""
    data = Path(re.search(r"AIOS_DATA_DIR='([^']+)'", line).group(1))  # type: ignore[union-attr]
    if approval := re.search(r"aios\.tools\.approve (\S+)", line):
        return bool(approval_item(data, approval.group(1))["status"] == "pending")
    assert "aios.tools.r2r_demo late-posting" in line, line
    return not erp_query(data, "SELECT 1 FROM gl_entries WHERE entry_no LIKE 'LATE-%'")


def _run_printed(work: Path) -> tuple[int, str, list[str]]:
    """Run the command without ``--act-as`` and do every printed step in bash; (exit code, output, steps done)."""
    env = {**UTF8_ENV, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    out: list[str] = []
    steps: list[str] = []
    with subprocess.Popen(_command(work), cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8") as demo:  # fmt: skip
        guard = threading.Timer(TIMEOUT_SECONDS, demo.kill)
        guard.start()
        try:
            assert demo.stdout
            for raw in demo.stdout:
                out.append(raw)
                if raw.startswith(BASH_LINE):
                    line = raw.removeprefix(BASH_LINE).strip()
                    assert _undone(line), f"the command did the step itself: {line}"
                    time.sleep(7)  # longer than one poll of the waiting command
                    assert _undone(line), f"the command did the step itself: {line}"
                    done = subprocess.run(["bash", "-c", line], cwd=REPO, env=env, capture_output=True, text=True,
                                          encoding="utf-8", check=False)  # fmt: skip
                    assert done.returncode == 0, (line, done.stderr)
                    steps.append(line)
        finally:
            guard.cancel()
            if demo.poll() is None and sys.exc_info()[0]:
                demo.kill()
    return demo.returncode, "".join(out), steps


def test_ac2_human_steps_are_printed_and_waited_for_or_done_with_act_as(
    real_run_dir: Path, acted: tuple[Path, str], tmp_path: Path
) -> None:
    code, out, steps = _run_printed(tmp_path)
    assert code == 0 and _last(out) == "RESULT: OK", out
    late = [i for i, line in enumerate(steps) if "late-posting" in line]
    # R02: five approvals. R15: three, the late entry, then the CFO.
    assert len(steps) == 10 and late == [8] and "human:cfo" in steps[-1], steps
    assert out.count("PowerShell: $env:") == len(steps), out
    sets = _sets(tmp_path)
    assert [sets[k][1]["wait_for_human"] for k in CASES] == [True, True, False]
    assert [sets[k][1]["real_person_decided"] for k in CASES] == [True, True, False]
    for key in ("r02", "r15"):
        _, runset, _ = sets[key]
        for action in (a for a in runset["human_actions"] if a["kind"] == "approval"):
            note = approval_item(Path(runset["data_dir"]), action["item"])["decision_note"]
            assert "requester" in note and "no real person" not in note and "act_as" not in action, note

    work, said = acted
    assert ">>> HUMAN STEP" not in said and BASH_LINE not in said, said
    for key in ("r02", "r15"):
        _, runset, _ = _sets(work)[key]
        human = [a for a in runset["human_actions"] if a["kind"] in ("approval", "late_posting")]
        assert runset["act_as"] == NAME and runset["real_person_decided"] is False, runset
        assert human and all(a["act_as"] == NAME and a["ok"] for a in human), human


def _sql(runset_dir: Path, statement: str) -> None:
    with closing(sqlite3.connect(runset_dir / "data" / TENANT / "erp.sqlite")) as con:
        assert con.execute(statement).rowcount > 0, statement
        con.commit()


def test_ac3_result_ok_only_when_all_three_cases_match(real_run_dir: Path, tmp_path: Path) -> None:
    good = tmp_path / "good"
    for key in CASES:
        shutil.copytree(runset_of(real_run_dir, key), good / key)
    work = tmp_path / "work"

    def judge(demo_dir: Path) -> subprocess.CompletedProcess[str]:
        return _demo(work, "--from-runs", str(demo_dir))

    done = judge(good)
    out = done.stdout
    assert done.returncode == 0 and _last(out) == "RESULT: OK", out + done.stderr
    for text in ("== R02: case", "== R15: case", "== R06: case", "verification_failed", "suspected_manipulation",
                 "turns, US$", "demo total", "R-B ledger: US$0.00 / 40（停止門檻 32）"):  # fmt: skip
        assert text in out, (text, out)
    assert out.count("evidence chain: ok") == 3 and "#####" not in out, out
    assert not work.exists(), "a run set or a ledger line was written: an agent was started"

    def broken(name: str, key: str, change: Any) -> None:
        copy = tmp_path / name
        shutil.copytree(good, copy)
        change(copy / key)
        bad = judge(copy)
        last = _last(bad.stdout)
        assert bad.returncode == 1 and last.startswith("RESULT: FAIL ") and key in last, (name, bad.stdout)

    # One fact of each case that only its acceptance tests check.
    period = "UPDATE periods SET status = '{}' WHERE period = '2026-10' AND entity_id = 'E-TW01'"
    broken("r02-open", "r02", lambda p: _sql(p, period.format("closing")))
    broken("r15-locked", "r15", lambda p: _sql(p, period.format("locked")))
    broken("r06-revenue", "r06", lambda p: _sql(
        p, "UPDATE gl_entries SET credit = credit + 1 WHERE account_id = '4101' AND period = '2026-10'"))
    broken("r15-missing", "r15", shutil.rmtree)

    def edit_evidence(runset_dir: Path) -> None:
        case_id = load(runset_dir)[0]["case_id"]
        path = runset_dir / "data" / TENANT / "evidence" / f"{case_id}.jsonl"
        first, rest = path.read_text(encoding="utf-8").split("\n", 1)
        record = json.loads(first)
        record["ts"] = "2000-01-01T00:00:00+00:00"
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n" + rest, encoding="utf-8")

    broken("r06-evidence", "r06", edit_evidence)


def test_ac4_epic_comment_has_command_output_costs_and_next_milestone_note(real_run_dir: Path) -> None:
    text = STATUS_MD.read_text(encoding="utf-8")
    found = re.search(r"^### RB-4 需求方指令.*?(?=^## |^### |\Z)", text, re.MULTILINE | re.DOTALL)
    assert found, "backlog/STATUS.md has no subsection 'RB-4 需求方指令'"
    section = found.group(0)
    for wanted in ("python tests/real_agent/run_rb_demo.py", "--act-as", "--from-runs", "RESULT: OK", "R-B ledger: US$",
                   "R02 acceptance: passed", "下一個里程碑（R2R 接上畫面）的 Story 由規劃端起草、需求方同意後才建立"):  # fmt: skip
        assert wanted in section, wanted

    turns, cost, seconds, runs = 0, 0.0, 0.0, 0
    for key in CASES:
        _, recs = load(runset_of(real_run_dir, key))
        of = (len(recs), sum(r["num_turns"] or 0 for r in recs), sum(r["total_cost_usd"] for r in recs),
              sum(r["duration_seconds"] for r in recs))  # fmt: skip
        row = rf"^\| {key.upper()} \|[^|\n]*\| {of[0]} \| {of[1]} \| {of[2]:.2f} \| {of[3]:.0f} \|"
        assert re.search(row, section, re.MULTILINE), f"no row matching the records of {key}: {of}"
        runs, turns, cost, seconds = runs + of[0], turns + of[1], cost + of[2], seconds + of[3]
    total = f"| 合計 | | {runs} | {turns} | {cost:.2f} | {seconds:.0f} |"
    assert total in section, total

    # The stated R-B total is one the ledger has reached (later runs only add lines).
    stated = re.search(r"R-B 累計花費：US\$(\d+\.\d\d)", section)
    reached = {f"{json.loads(x)['cumulative_usd']:.2f}"
               for x in DEFAULT_LEDGER.read_text(encoding="utf-8").splitlines() if x.strip()}  # fmt: skip
    assert stated and stated.group(1) in reached, (stated and stated.group(1), reached)
