"""payment.apply (XAIOS-147, D2-5): a full, exactly matching payment zeroes the receivable.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The invoice and its AR item (220,500.00) are written straight into the ERP: the scripted agent has no contract
step, and a 210,000.00 net order is above the 200,000 contract skip threshold, so the real invoice.issue
(XAIOS-146) path cannot produce this amount here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool


def test_payment_apply_full_payment_zeroes_receivable(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("payment apply")

    async def prepare(a: FakeAgent) -> dict[str, Any]:
        invoice_id, invoice_no = await a.to_invoiced_order(case_id)
        return {"invoice_id": invoice_id, "invoice_no": invoice_no, "step": await a.to_receivable(case_id, invoice_no)}

    ready = agent.run(prepare)
    done = tool(agent.env, "demo", "customer-input", "customer-payment", "--customer", "C-1001",
                "--amount", "220500", "--reference", ready["invoice_no"])
    assert done.returncode == 0, done.stderr
    receipt_id = agent.payment_rows()["receipts"][0][0]

    async def collect(a: FakeAgent) -> dict[str, Any]:
        await a.receivable_done(ready["step"], case_id)
        return await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": ready["invoice_id"],
                                               "amount_twd": 220500})

    out = agent.run(collect)
    derived = out["simulated"]["derived"]
    assert float(derived["match_confidence"]) == 1.0 and float(derived["difference_twd"]) == 0
    assert out["simulated"]["approval_required"] is False
    assert out["executed"]["state"] == "verified"
    rows = agent.payment_rows()
    assert rows["ar"] == [(ready["invoice_id"], 220500.0, 0.0)]
    assert [r[4] for r in rows["receipts"]] == [0.0]
    assert rows["applications"] == [(receipt_id, ready["invoice_id"], 220500.0)]
