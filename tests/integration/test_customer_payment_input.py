"""Customer payment input (XAIOS-147, D2-5): evidence, bank.receipt event and a bank receipt row.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The invoice and its AR item (220,500.00) are written straight into the ERP: the scripted agent has no contract
step, and a 210,000.00 net order is above the 200,000 contract skip threshold, so the real invoice.issue
(XAIOS-146) path cannot produce this amount here.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool


def test_customer_payment_records_bank_receipt_with_source(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("customer payment")

    async def prepare(a: FakeAgent) -> dict[str, Any]:
        _, invoice_no = await a.to_invoiced_order(case_id)
        before = [r for r in (await a.evidence(case_id))[0] if r["kind"] == "external_input"]
        return {"invoice_no": invoice_no, "step": await a.to_receivable(case_id, invoice_no), "before": len(before)}

    ready = agent.run(prepare)
    done = tool(agent.env, "demo", "customer-input", "customer-payment", "--customer", "C-1001",
                "--amount", "220500", "--reference", ready["invoice_no"], "--transaction-id", "T-PAY-1")
    assert done.returncode == 0, done.stderr

    async def read(a: FakeAgent) -> dict[str, Any]:
        records, verified = await a.evidence(case_id)
        completed = await a.receivable_done(ready["step"], case_id)
        return {"records": records, "verified": verified, "event": completed,
                "step": await a.step_of(case_id, "receivable")}

    out = agent.run(read)
    inputs = [r for r in out["records"] if r["kind"] == "external_input"]
    assert len(inputs) == ready["before"] + 1 and out["verified"]["ok"] is True
    payment = [r for r in inputs if r["data"]["untrusted"].get("type") == "customer_payment"]
    assert len(payment) == 1 and payment[0]["data"]["untrusted"]["transaction_id"] == "T-PAY-1"
    source = json.loads(out["event"]["source"]["untrusted"])
    assert source["type"] == "demo_operator" and source["transaction_id"] == "T-PAY-1"
    database = agent.data_root / "demo-tw-mfg" / "erp.sqlite"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        rows = con.execute("SELECT payer, amount_twd, reference, unapplied_twd FROM bank_receipts").fetchall()
    assert rows == [("C-1001", 220500.0, ready["invoice_no"], 220500.0)]
    assert out["step"]["status"] == "done"
