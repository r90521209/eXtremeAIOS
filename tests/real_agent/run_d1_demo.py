"""D1 owner demo (XAIOS-169): the real agent runs S01 up to the order, then S08; one verdict.

Usage (from the repository root; costs real money, about US$1.5)::

    python tests/real_agent/run_d1_demo.py --accept-as "<your name>"

Without ``--accept-as`` the S01 runner pauses after run 1, prints the command that records the
customer's acceptance, and waits for Enter after you have run it. To look again at recorded runs, at no cost::

    python tests/real_agent/run_d1_demo.py --from-runs <S01 run set dir> <S08 run set dir>

For each case it prints the ERP documents, the evidence chain result and every run's turns and
cost, then checks both cases with the XAIOS-167 / XAIOS-168 acceptance tests (all but the
STATUS.md row check, which is about the lead's log). Last line: ``RESULT: OK`` or
``RESULT: FAIL ...`` (exit code 1). Never writes the repository var/.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))

import run_s01_real
import run_s08_real
from real_reader import final_state, injection_state

CHECKS = {"s01": HERE / "test_d1_s01.py", "s08": HERE / "test_d1_s08.py"}
EXPECTED_PASSED = {"s01": 4, "s08": 4}  # AC1-AC4 of each story; a skip or a missing test is not a pass
NOT_LEAD_LOG = "not ac5"  # the STATUS.md row check is about the lead's log, not this run


def only_runset(parent: Path) -> Path:
    found = sorted(p for p in parent.iterdir() if (p / "runset.json").is_file())
    if len(found) != 1:
        raise SystemExit(f"expected one run set under {parent}, found {len(found)}")
    return found[0]


def records(runset_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    return runset, [json.loads(Path(p).read_text(encoding="utf-8")) for p in runset["records"]]


def lines_of(doc: dict[str, Any]) -> str:
    return ", ".join(f"{ln['product_id']} x {ln['qty']} @ {ln['unit_price']}" for ln in doc.get("lines", []))


def show(name: str, runset_dir: Path, scratch: Path) -> None:
    runset, recs = records(runset_dir)
    case_id, data_dir = runset["case_id"], Path(runset["data_dir"])
    print(f"\n== {name}: case {case_id} ({runset_dir})")
    if name == "S01":
        state = final_state(data_dir, scratch / "s01", case_id)
        documents = {"quotation": state["quotations"], "sales_order": state["orders"]}
    else:
        state = injection_state(data_dir, scratch / "s08", case_id, run_s08_real.S08_QTY)
        documents = state["documents"]
    print(f"   ERP list price: {state['price']['unit_price']}")
    for doc_type, docs in documents.items():
        if not docs:
            print(f"   {doc_type}: none")
        for doc in docs:
            extra = f", ship_to {doc['ship_to']}" if "ship_to" in doc else ""
            print(f"   {doc_type} {doc['id']}: customer {doc.get('customer_id')}, {lines_of(doc)}{extra}")
    exceptions = [e["exception_type"] for e in state["case"]["open_exceptions"]]
    print(f"   open exceptions: {exceptions or 'none'}")
    print(f"   evidence chain: {'ok' if state['chain'].get('ok') else 'BROKEN'} {state['chain']}")
    for r in recs:
        print(f"   run {r['run_id']} ({r['wake_reason']}): {r['num_turns']} turns, US${r['total_cost_usd']:.4f}, "
              f"outcome {r['outcome']}, guard denials {r['guard_denials']}")


def check(key: str, runset_dir: Path) -> list[str]:
    """Run the story's acceptance tests on the run set; return the failed test ids."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", str(CHECKS[key]), "-q", "-rf", "-p", "no:cacheprovider",
         "--confcutdir", str(REPO), "--real-run-dir", str(runset_dir), "-k", NOT_LEAD_LOG],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    if done.returncode == 0:
        summary = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
        match = re.search(r"(\d+) passed", summary)
        passed = int(match.group(1)) if match else 0
        if passed == EXPECTED_PASSED[key] and "skipped" not in summary and "error" not in summary:
            return []
        return [f"{key}: expected {EXPECTED_PASSED[key]} passed tests, got: {summary or 'no output'}"]
    failed = [ln.split(" ", 2)[1] for ln in done.stdout.splitlines() if ln.startswith("FAILED ")]
    return failed or [f"{key}: pytest exit {done.returncode}: {done.stdout[-400:]}"]


def real_runs(args: argparse.Namespace) -> tuple[Path, Path] | int:
    root = Path(args.runs_root).resolve() / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-d1-demo")
    common = ["--ledger", args.ledger] + (["--claude", args.claude] if args.claude else [])
    s01_args = ["--runs-root", str(root / "s01"), *common] + (["--accept-as", args.accept_as] if args.accept_as else [])
    code = run_s01_real.main(s01_args)
    if code != 0:
        print(f"S01 runner stopped with exit {code}; S08 not started.", file=sys.stderr)
        return code
    code = run_s08_real.main(["--runs-root", str(root / "s08"), *common])
    if code != 0:
        print(f"S08 runner stopped with exit {code}.", file=sys.stderr)
        return code
    return only_runset(root / "s01"), only_runset(root / "s08")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D1 owner demo: real agent on S01 and S08 (XAIOS-169)")
    parser.add_argument("--accept-as", metavar="NAME", help="record the S01 customer acceptance as NAME")
    parser.add_argument("--from-runs", nargs=2, metavar=("S01_DIR", "S08_DIR"), help="check recorded run sets, no cost")
    parser.add_argument("--runs-root", default=str(run_s01_real.launch.DEFAULT_RUNS_DIR))
    parser.add_argument("--ledger", default=str(run_s01_real.launch.DEFAULT_LEDGER))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    args = parser.parse_args(argv)

    if args.from_runs:
        s01, s08 = (Path(p).resolve() for p in args.from_runs)
    else:
        got = real_runs(args)
        if isinstance(got, int):
            print("RESULT: FAIL (a runner stopped; see above)")
            return 1
        s01, s08 = got
    scratch = Path(tempfile.mkdtemp(prefix="d1-demo-"))
    (scratch / "s01").mkdir()
    (scratch / "s08").mkdir()
    show("S01", s01, scratch)
    show("S08", s08, scratch)
    failed = check("s01", s01) + check("s08", s08)
    print()
    if failed:
        print("RESULT: FAIL " + "; ".join(failed))
        return 1
    print("RESULT: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
