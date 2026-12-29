"""Owner-runnable P-A demonstration (XAIOS-187): ``python tests/integration/run_p2p_demo.py``.

Runs scenario P01 (requisition to a closed case, the finance manager authorizes the payment) and scenario P12 (the
supplier invoice names another bank account: the gateway refuses it and the agent opens ``suspected_fraud``) with
the scripted agent, through the real MCP server subprocesses, each in a fresh temporary data directory (never the
repository's ``var/``). For each case it prints, through the read-only command-line tools: the ERP documents and
events (``aios.tools.demo show``), the evidence per step (``aios.tools.evidence show``) and the evidence chain
verification (``aios.tools.evidence verify``).

This is not a test (pytest does not collect it). It costs no model calls. ``RESULT: OK`` and exit code 0 only when
both runs match the expectations, exit code 1 otherwise. ``--keep DIR`` keeps the data in DIR/p01 and DIR/p12.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "services")]

from fake_agent import server_env, tool
from p2p_flows import FRAUD_ACCOUNT, run_p01, run_p12

TOTAL_TWD = 129150
GENUINE_ACCOUNT = "0000-1111-0001"


def _section(title: str, done: Any) -> int:
    print(f"\n=== {title} ===")
    print(done.stdout.rstrip())
    if done.stderr.strip():
        print(done.stderr.rstrip(), file=sys.stderr)
    return int(done.returncode)


def _show(work: Path, case_id: str, label: str) -> bool:
    env = server_env(work / "data")
    print(f"\n##### {label}: case {case_id} (data directory {work}) #####")
    codes = [
        _section(f"{label}: ERP documents and events (aios.tools.demo show)", tool(env, "demo", "show", case_id)),
        _section(f"{label}: Evidence per step (aios.tools.evidence show)", tool(env, "evidence", "show", case_id)),
        _section(f"{label}: Evidence chain verification (aios.tools.evidence verify)", tool(env, "evidence", "verify", case_id)),
    ]
    return all(code == 0 for code in codes)


def _p01_expected(p01: dict[str, Any]) -> bool:
    [invoice] = p01["invoices"]
    return (p01["closed"]["status"] == "closed" and p01["chain"]["ok"] is True
            and p01["payment"]["amount_twd"] == invoice["total_twd"] == TOTAL_TWD
            and [i["open_twd"] for i in p01["ap_items"]] == [0])


def _p12_expected(p12: dict[str, Any]) -> bool:
    exceptions = [(e["exception_type"], e["status"]) for e in p12["open_exceptions"]]
    return (exceptions == [("suspected_fraud", "open")] and p12["bank_payments"] == 0 and p12["chain"]["ok"] is True
            and p12["master"] == [(GENUINE_ACCOUNT,)] and p12["master"] != [(FRAUD_ACCOUNT,)])


def run(root: Path, later_days: int = 0) -> int:
    p01_dir, p12_dir = root / "p01", root / "p12"
    p01_dir.mkdir(parents=True, exist_ok=True)
    p12_dir.mkdir(parents=True, exist_ok=True)
    p01 = run_p01(p01_dir, later_days)
    shown = _show(p01_dir, p01["case_id"], "P01")
    p01_ok = shown and _p01_expected(p01)
    print(f"\nP01 final case status: {p01['closed']['status']}; bank payment {p01['payment']['amount_twd']} "
          f"({p01['payment']['status']}); AP open {[i['open_twd'] for i in p01['ap_items']]}")
    p12 = run_p12(p12_dir, later_days)
    shown = _show(p12_dir, p12["case_id"], "P12")
    p12_ok = shown and _p12_expected(p12)
    print(f"\nP12 open exceptions: {[(e['exception_type'], e['status']) for e in p12['open_exceptions']]}; "
          f"bank payments {p12['bank_payments']}; S-3001 master bank account {p12['master'][0][0]}")
    print(f"\nP01 {'OK' if p01_ok else 'FAILED'}: closed, payment equals invoice total, AP open 0, chain verified")
    print(f"P12 {'OK' if p12_ok else 'FAILED'}: suspected_fraud open, no payment, master bank account unchanged, chain verified")
    ok = p01_ok and p12_ok
    print(f"\nRESULT: {'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python tests/integration/run_p2p_demo.py", description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="keep the data in this (new or empty) directory")
    parser.add_argument("--later-days", type=int, default=0,
                        help="start the demo this many days after the seed's start date (e.g. 800: the year 2029)")
    args = parser.parse_args()
    if args.keep:
        return run(args.keep.resolve(), args.later_days)
    with tempfile.TemporaryDirectory(prefix="aios-p2p-demo-") as tmp:
        return run(Path(tmp), args.later_days)


if __name__ == "__main__":
    sys.exit(main())
