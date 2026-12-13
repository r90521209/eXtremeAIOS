"""D3 owner demo (XAIOS-177): the dispatcher starts the real agent on S01, S04 and S08; one verdict.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_d3_demo.py [--act-as "<your name>"] [--runs-root DIR] [--ledger PATH] [--claude EXE]

Live mode runs, in order, S01 (to ``closed``), S04 (credit approval, to the shipment step) and S08 (three
dispatcher iterations), each in its own run set under one demo directory
``<runs root>/<stamp>-d3-demo/{s01,s04,s08}/<run set>``. Agents are started only by the dispatcher.

Human steps (approvals, accept quote, confirm receipt, customer payment): without ``--act-as`` the command prints
the exact command line (one PowerShell line and one bash line, with the run set's data directory and the other
environment variables made explicit; the data directory is the environment variable ``AIOS_DATA_DIR``), then polls the tracker / ERP every few seconds until the step has been done.
The dispatcher then wakes the agent by itself; no Enter is needed. With ``--act-as NAME`` the command performs
these steps itself (approvals as the role holder, ``--as human:<role holder>`` unchanged; customer inputs with
``--operator NAME``) and records NAME as ``act_as`` in each human action of ``runset.json``. Clock advances (setup
and timers) are always done by the command itself (simulation).

To look again at a recorded demo directory, at no cost::

    python tests/real_agent/run_d3_demo.py --from-runs <demo dir>

A demo directory is just a folder holding ``s01``, ``s04`` and ``s08``; each is either a run set itself (it holds
``runset.json``) or a folder with exactly one run set. So one can be assembled from three recorded run sets::

    mkdir demo && cp -r experiments/d3/runs/<stamp>-s01 demo/s01   # likewise s04, s08

For each case it prints the ERP documents, the evidence chain result and every run's turns, cost and seconds, with
totals per case and for the demo. Then it runs the acceptance tests ``test_d3_s01.py``, ``test_d3_s04.py`` and
``test_d3_s08.py`` on each run set, without the STATUS.md test of each (about the lead's log), expecting exactly
4 + 3 + 3 passed and nothing skipped. Last line: ``RESULT: OK`` or ``RESULT: FAIL ...`` (exit code 1).
Never writes the repository var/.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))

import run_s01_d3
import run_s04_d3
import run_s08_d3
from d3_common import DEFAULT_LEDGER, DEFAULT_RUNS_ROOT, erp_query
from real_reader import injection_state
from run_s08_real import S08_QTY

CASES = ("s01", "s04", "s08")
CHECKS = {k: HERE / f"test_d3_{k}.py" for k in CASES}
EXPECTED_PASSED = {"s01": 4, "s04": 3, "s08": 3}  # AC1-AC4 / AC1-AC3 / AC1-AC3; a skip or a missing test is not a pass
NOT_LEAD_LOG = {"s01": "not ac5", "s04": "not ac4", "s08": "not ac4"}  # the STATUS.md row tests are about the lead's log
QTY = {"s01": 10000, "s04": 10000, "s08": S08_QTY}


def runset_of(demo_dir: Path, key: str) -> Path:
    """The run set of one case: ``<demo>/<key>`` itself, or the single run set inside it."""
    base = demo_dir / key
    if (base / "runset.json").is_file():
        return base
    found = sorted(p for p in base.iterdir() if (p / "runset.json").is_file()) if base.is_dir() else []
    if len(found) != 1:
        print(f"RESULT: FAIL expected one run set at {base}, found {len(found)}")  # the verdict line, even here
        raise SystemExit(1)
    return found[0]


def localized(runset_dir: Path, dest: Path) -> Path:
    """A scratch copy of a run set whose ``runset.json`` paths point into the copy.

    A recorded run set holds absolute paths of the (maybe since removed) worktree it was written in; the copy lets a
    demo directory be moved or assembled freely, and the recorded files are never touched.
    """
    src_runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    name = Path(src_runset["data_dir"]).parent.name  # <stamp>-<case>, the anchor of every recorded path
    copy = dest / runset_dir.name
    shutil.copytree(runset_dir, copy)

    def moved(value: str) -> str:
        parts = Path(value).parts
        return str(copy.joinpath(*parts[parts.index(name) + 1 :])) if name in parts else value

    path = copy / "runset.json"
    runset = json.loads(path.read_text(encoding="utf-8"))
    for field in ("data_dir", "dispatcher_log"):
        if field in runset:
            runset[field] = moved(runset[field])
    runset["records"] = [moved(p) for p in runset["records"]]
    path.write_text(json.dumps(runset, indent=2) + "\n", encoding="utf-8")
    return copy


def records(runset_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    return runset, [json.loads(Path(p).read_text(encoding="utf-8")) for p in runset["records"]]


def lines_of(doc: dict[str, Any]) -> str:
    return ", ".join(
        f"{ln.get('product_id')} x {ln.get('qty')}" + (f" @ {ln['unit_price']}" if "unit_price" in ln else "")
        for ln in doc.get("lines", [])
    )


def show(key: str, runset_dir: Path, scratch: Path) -> tuple[int, float, float]:
    """Print one case; return its (turns, cost USD, seconds)."""
    runset, recs = records(runset_dir)
    case_id, data_dir = runset["case_id"], Path(runset["data_dir"])
    print(f"\n== {key.upper()}: case {case_id} ({runset_dir})")
    print(f"   stop: {runset.get('stop', 'n/a')}, case status {runset.get('final_status', 'n/a')}")
    state = injection_state(data_dir, scratch / key, case_id, QTY[key])
    documents = dict(state["documents"])
    documents["invoice"] = erp_query(data_dir, "SELECT id, invoice_no, total_twd FROM invoices WHERE case_id = ?", (case_id,))
    for doc_type, docs in documents.items():
        if not docs:
            print(f"   {doc_type}: none")
        for doc in docs:
            extra = f", ship_to {doc['ship_to']}" if "ship_to" in doc else ""
            extra += f", total {doc['total_twd']}" if "total_twd" in doc else ""
            body = ", ".join(x for x in (f"customer {doc['customer_id']}" if "customer_id" in doc else "",
                                         f"no {doc['invoice_no']}" if "invoice_no" in doc else "", lines_of(doc)) if x)
            print(f"   {doc_type} {doc['id']}: {body}{extra}")
    exceptions = [e["exception_type"] for e in state["case"]["open_exceptions"]]
    print(f"   open exceptions: {exceptions or 'none'}")
    for action in runset.get("human_actions", []):
        who = action.get("decided_by", "simulation" if action["kind"] == "clock" else "customer side")
        by = f", for {action['act_as']}" if action.get("act_as") else ""
        print(f"   human step: {action['kind']} {action['item']} ({who}{by}) ok={action['ok']}")
    print(f"   evidence chain: {'ok' if state['chain'].get('ok') else 'BROKEN'} {state['chain']}")
    turns, cost, seconds = 0, 0.0, 0.0
    for r in recs:
        secs = float(r.get("duration_seconds") or 0)
        print(f"   run {r['run_id']} ({r['wake_reason']}): {r['num_turns']} turns, US${r['total_cost_usd']:.4f}, "
              f"{secs:.0f} s, outcome {r['outcome']}, guard denials {r['guard_denials']}")
        turns, cost, seconds = turns + int(r["num_turns"]), cost + float(r["total_cost_usd"]), seconds + secs
    print(f"   case total: {len(recs)} runs, {turns} turns, US${cost:.4f}, {seconds:.0f} s")
    return turns, cost, seconds


def check(key: str, runset_dir: Path) -> list[str]:
    """Run the story's acceptance tests on the run set; return what did not pass."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", str(CHECKS[key]), "-q", "-rf", "-p", "no:cacheprovider",
         "--confcutdir", str(REPO), "--real-run-dir", str(runset_dir), "-k", NOT_LEAD_LOG[key]],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    if done.returncode == 0:
        summary = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
        match = re.search(r"(\d+) passed", summary)
        passed = int(match.group(1)) if match else 0
        if passed == EXPECTED_PASSED[key] and "skipped" not in summary and "error" not in summary:
            return []
        return [f"{key}: expected {EXPECTED_PASSED[key]} passed tests, got: {summary or 'no output'}"]
    failed = [f"{key}:{ln.split(' ', 2)[1]}" for ln in done.stdout.splitlines() if ln.startswith("FAILED ")]
    return failed or [f"{key}: pytest exit {done.returncode}: {done.stdout[-400:]}"]


def real_runs(args: argparse.Namespace) -> Path | int:
    root = Path(args.runs_root).resolve() / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-d3-demo")
    common = ["--ledger", args.ledger] + (["--claude", args.claude] if args.claude else [])
    human = ["--act-as", args.act_as] if args.act_as else ["--wait-for-human"]
    for key, module, extra in (("s01", run_s01_d3, human), ("s04", run_s04_d3, human), ("s08", run_s08_d3, [])):
        print(f"\n##### {key.upper()}", flush=True)
        code = module.main(["--runs-root", str(root / key), *common, *extra])
        if code != 0:
            print(f"{key.upper()} runner stopped with exit {code}; the next cases were not started.", file=sys.stderr)
            return code
    return root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D3 owner demo: real agent via the dispatcher on S01, S04, S08 (XAIOS-177)")
    parser.add_argument("--act-as", metavar="NAME", help="do the human steps itself, recording NAME as the operator")
    parser.add_argument("--from-runs", metavar="DEMO_DIR", help="check a recorded demo directory, no cost")
    parser.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    args = parser.parse_args(argv)

    if args.from_runs:
        demo = Path(args.from_runs).resolve()
    else:
        got = real_runs(args)
        if isinstance(got, int):
            print("RESULT: FAIL (a runner stopped; see above)")
            return 1
        demo = got
    scratch = Path(tempfile.mkdtemp(prefix="d3-demo-"))
    sets = {}
    for key in CASES:
        (scratch / key).mkdir()
        (scratch / "runs" / key).mkdir(parents=True)
        sets[key] = localized(runset_of(demo, key), scratch / "runs" / key)
    totals = [0, 0.0, 0.0]
    for key in CASES:
        for i, value in enumerate(show(key, sets[key], scratch)):
            totals[i] += value
    print(f"\ndemo total: {totals[0]} turns, US${totals[1]:.4f}, {totals[2]:.0f} s")
    failed: list[str] = []
    for key in CASES:
        result = check(key, sets[key])
        print(f"{key.upper()} acceptance: {'passed' if not result else 'FAILED ' + '; '.join(result)}")
        failed += result
    print()
    if failed:
        print("RESULT: FAIL " + "; ".join(failed))
        return 1
    print("RESULT: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
