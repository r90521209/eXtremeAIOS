"""Owner-runnable D2 demonstration (XAIOS-150): ``python tests/integration/run_d2_demo.py``.

Runs scenario S01 (10,000 pcs at 10.5, inquiry to a closed case) and scenario S04 (overdue customer over the
limit: the credit manager approves, then the goods ship) with the scripted agent, through the real MCP server
subprocesses, each in a fresh temporary data directory (never the repository's ``var/``). For each case it prints,
through the read-only command-line tools: the ERP documents and events (``aios.tools.demo show``), the evidence
per step (``aios.tools.evidence show``) and the evidence chain verification (``aios.tools.evidence verify``).

This is not a test (pytest does not collect it). It costs no model calls. Exit code 0 when both runs finished and
both chains verify, 1 otherwise. ``--keep DIR`` keeps the data in DIR/s01 and DIR/s04 instead of temporary directories.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "services")]

from d2_flows import run_s01, run_s04
from fake_agent import server_env, tool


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


def run(root: Path) -> int:
    s01_dir, s04_dir = root / "s01", root / "s04"
    s01_dir.mkdir(parents=True, exist_ok=True)
    s04_dir.mkdir(parents=True, exist_ok=True)
    s01 = run_s01(s01_dir)
    s01_ok = _show(s01_dir, s01["case_id"], "S01") and s01["closed"]["status"] == "closed" and s01["chain"]["ok"] is True
    print(f"\nS01 final case status: {s01['closed']['status']}")
    s04 = run_s04(s04_dir)
    released = s04["order"]["credit_status"] == "released" and s04["shipped"]["executed"]["state"] == "verified"
    s04_ok = _show(s04_dir, s04["case_id"], "S04") and released and s04["chain"]["ok"] is True
    print(f"\nS04 credit approval: {s04['early']['state']} until {s04['approval']['approver_role']} approved; "
          f"order credit_status {s04['order_early']['credit_status']} -> {s04['order']['credit_status']}; "
          f"shipment {s04['shipments'][0]['status']}")
    print(f"\nS01 {'OK' if s01_ok else 'FAILED'}: closed, chain verified")
    print(f"S04 {'OK' if s04_ok else 'FAILED'}: approved then shipped, chain verified")
    ok = s01_ok and s04_ok
    print(f"\nRESULT: {'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python tests/integration/run_d2_demo.py", description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="keep the data in this (new or empty) directory")
    args = parser.parse_args()
    if args.keep:
        return run(args.keep.resolve())
    with tempfile.TemporaryDirectory(prefix="aios-d2-demo-") as tmp:
        return run(Path(tmp))


if __name__ == "__main__":
    sys.exit(main())
