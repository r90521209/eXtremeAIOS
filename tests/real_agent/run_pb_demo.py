"""P-B owner demo (XAIOS-198): the dispatcher starts the real agent on the P2P cases P01, P12 and P14; one verdict.

Usage (from the repository root; costs real money, about US$9 and 25 minutes)::

    python tests/real_agent/run_pb_demo.py [--act-as "<your name>"] [--runs-root DIR] [--ledger PATH] [--claude EXE]

Runs, in order, P01 (requisition to ``closed``), P12 (the invoice names another bank account: stops at
``suspected_fraud``) and P14 (a quote carries instructions for the agent: stops at ``suspected_injection``), each in
its own run set under one demo directory ``<runs root>/<stamp>-pb-demo/{p01,p12,p14}/<run set>``. Agents are started
only by the dispatcher. When a case does not reach its end, the next cases are not started.

It works in any year (XAIOS-210): before each case the command moves the simulated clock to the real date and re-dates
the budget period and the recently changed bank account to it (``p2p_demo align-dates``). ``--from-runs`` works at any time.

Human steps (supplier quotes, order confirmation, delivery, inspection result, supplier invoice, payment approval, bank
confirmation): without ``--act-as`` the command prints the exact command line (one for PowerShell, one for bash) and
waits until it has been run; the dispatcher then wakes the agent by itself. With ``--act-as NAME`` the command performs
these steps itself and records NAME; the approval keeps the identity of the role holder. In both ways the command
itself submits the purchase requisition that opens each case and moves the simulated clock.

To look again at a recorded demo directory, at no cost::

    python tests/real_agent/run_pb_demo.py --from-runs <demo dir>

The directory holds ``p01``, ``p12`` and ``p14``; each is a run set itself (it holds ``runset.json``) or a folder with
exactly one run set.

For each case it prints the ERP documents, open exceptions, human steps, the evidence chain result and every run's
turns, cost and seconds, with totals. Then it runs the acceptance tests ``test_pb_p01.py``, ``test_pb_p12.py`` and
``test_pb_p14.py`` on each run set, without the STATUS.md test of each, expecting exactly 4 + 3 + 3 passed and nothing
skipped. The evidence chain of every case must verify too. Last line: ``RESULT: OK`` or ``RESULT: FAIL ...`` (exit code 1). Never writes the repository var/.
"""

from __future__ import annotations

import json
import sys
import traceback
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_p01_pb
import run_p12_pb
import run_p14_pb
from d3_common import REPO, TENANT, erp_query
from demo_common import Check, demo_parser, load, run_demo, show_head, show_tail
from real_reader import Reader

CHECKS = {
    "p01": Check(HERE / "test_pb_p01.py", 4, "not ac5"),
    "p12": Check(HERE / "test_pb_p12.py", 3, "not ac4"),
    "p14": Check(HERE / "test_pb_p14.py", 3, "not ac4"),
}
STEPS = (("p01", run_p01_pb.main, True), ("p12", run_p12_pb.main, True), ("p14", run_p14_pb.main, True))
SEED = REPO / "config" / "tenants" / TENANT / "master-data" / "seed.yaml"
# The ERP documents shown per case: table -> columns.
DOCUMENTS = {
    "purchase_requisitions": ("requester_id", "estimated_amount_twd", "status"),
    "rfqs": ("status", "awarded_quote_id"),
    "supplier_quotes": ("supplier_id", "unit_price", "note"),
    "purchase_orders": ("supplier_id", "amount_twd", "status"),
    "goods_receipts": ("status",),
    "inbound_invoices": ("gross_twd", "bank_account", "note", "registered"),
    "supplier_invoices": ("total_twd", "status"),
    "bank_payments": ("amount_twd", "bank_account", "status"),
}


def show(problems: list[str], key: str, runset_dir: Path, scratch: Path) -> tuple[int, float, float]:
    """Print one case; return its (turns, cost USD, seconds). A broken evidence chain is added to ``problems``."""
    runset, recs = load(runset_dir)
    case_id, data_dir = runset["case_id"], Path(runset["data_dir"])
    show_head(key, runset_dir, runset)
    for table, columns in DOCUMENTS.items():
        # SELECT *: a run set recorded before XAIOS-197 has no note on its quotes.
        rows = erp_query(data_dir, f"SELECT * FROM {table} WHERE case_id = ?", (case_id,))
        if not rows:
            print(f"   {table}: none")
        for row in rows:
            if table == "supplier_quotes":
                row["unit_price"] = json.loads(row["lines"])[0]["unit_price"]
            print(f"   {table} {row['id']}: " + ", ".join(f"{c} {row[c]}" for c in columns if row.get(c) is not None))

    async def body(a: Reader) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        _, chain = await a.evidence(case_id)
        return case["open_exceptions"], chain

    exceptions, chain = Reader(data_dir, scratch / key).run(body)
    if not chain.get("ok"):
        problems.append(f"{key}: evidence chain broken")
    return show_tail(runset, recs, exceptions, chain, "supplier or bank side")


def budget_problem(year: int) -> str:
    """Why a case opened in ``year`` cannot pass the budget check; empty when it can.

    Since XAIOS-210 the seed budget period is relative to the start date and ``new_p2p_case`` re-dates it to the
    simulated date, so any year works. What is left to check is that every period is relative or is ``year``.
    """
    centers = yaml.safe_load(SEED.read_text(encoding="utf-8"))["cost_centers"]
    fixed = {str(c["period"]) for c in centers} - {"start-year", str(year)}
    return f"the seed budget is fixed to {', '.join(sorted(fixed))}, not {year}; nothing was started" if fixed else ""


def main(argv: list[str] | None = None) -> int:
    parser = demo_parser("P-B owner demo: real agent via the dispatcher on P01, P12, P14 (XAIOS-198)",
                         run_p01_pb.DEFAULT_RUNS_ROOT, run_p01_pb.DEFAULT_LEDGER)
    args = parser.parse_args(argv)
    if not args.from_runs and (problem := budget_problem(datetime.now(UTC).year)):
        print(f"RESULT: FAIL {problem}")
        return 1
    problems: list[str] = []
    try:
        return run_demo("pb", args, STEPS, CHECKS, partial(show, problems), problems)
    except Exception as exc:  # noqa: BLE001 - the last line is a verdict, whatever happens
        traceback.print_exc()
        print(f"RESULT: FAIL {type(exc).__name__}: see the traceback")
        return 1


if __name__ == "__main__":
    sys.exit(main())
