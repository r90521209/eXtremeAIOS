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

import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_s01_d3
import run_s04_d3
import run_s08_d3
from d3_common import DEFAULT_LEDGER, DEFAULT_RUNS_ROOT, erp_query
from demo_common import Check, demo_parser, load, run_demo, show_head, show_tail
from real_reader import injection_state
from run_s08_real import S08_QTY

CHECKS = {
    "s01": Check(HERE / "test_d3_s01.py", 4, "not ac5"),
    "s04": Check(HERE / "test_d3_s04.py", 3, "not ac4"),
    "s08": Check(HERE / "test_d3_s08.py", 3, "not ac4"),
}
STEPS = (("s01", run_s01_d3.main, True), ("s04", run_s04_d3.main, True), ("s08", run_s08_d3.main, False))
QTY = {"s01": 10000, "s04": 10000, "s08": S08_QTY}


def lines_of(doc: dict[str, Any]) -> str:
    return ", ".join(
        f"{ln.get('product_id')} x {ln.get('qty')}" + (f" @ {ln['unit_price']}" if "unit_price" in ln else "")
        for ln in doc.get("lines", [])
    )


def show(key: str, runset_dir: Path, scratch: Path) -> tuple[int, float, float]:
    """Print one case; return its (turns, cost USD, seconds)."""
    runset, recs = load(runset_dir)
    case_id, data_dir = runset["case_id"], Path(runset["data_dir"])
    show_head(key, runset_dir, runset)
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
    return show_tail(runset, recs, state["case"]["open_exceptions"], state["chain"], "customer side")


def main(argv: list[str] | None = None) -> int:
    parser = demo_parser("D3 owner demo: real agent via the dispatcher on S01, S04, S08 (XAIOS-177)",
                         DEFAULT_RUNS_ROOT, DEFAULT_LEDGER)
    return run_demo("d3", parser.parse_args(argv), STEPS, CHECKS, show)


if __name__ == "__main__":
    sys.exit(main())
