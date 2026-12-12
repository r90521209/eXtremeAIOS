"""reconciliation.close (XAIOS-154, D2-5b): a fully paid order closes with no difference and no approval.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The whole chain is real (credit, reserve, ship, invoice with finance_manager approval, customer payment,
payment.apply): 10,000 pcs at 10.5 is 105,000 net, below the 200,000 contract skip threshold; the invoice is 110,250.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool

PRODUCT, QTY, PRICE = "P-CN-0401", 10000, 10.5
ADDRESS = "台北市內湖區瑞光路100號"


def test_reconciliation_close_without_difference(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("reconciliation close")

    async def prepare(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        assert shipped["executed"]["state"] == "verified"
        a.advance_clock(26)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-12
        simulation = await a.invoice_simulate(case_id, order_id, {
            "order_id": order_id, "shipment_id": shipped["executed"]["erp_refs"]["document_id"]})
        issued = await a.invoice_issue(case_id, simulation, "human:fin.mgr")
        assert issued["executed"]["state"] == "verified"
        [invoice] = await a.invoices_of(order_id)
        return {"order_id": order_id, "invoice": invoice, "step": await a.invoiced_to_receivable(case_id, invoice)}

    ready = agent.run(prepare)
    invoice = ready["invoice"]
    done = tool(agent.env, "demo", "customer-input", "customer-payment", "--customer", "C-1001",
                "--amount", str(invoice["total_twd"]), "--reference", invoice["invoice_no"])
    assert done.returncode == 0, done.stderr
    receipt_id = agent.payment_rows()["receipts"][0][0]

    async def collect(a: FakeAgent) -> dict[str, Any]:
        await a.receivable_done(ready["step"], case_id)
        paid = await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": invoice["id"],
                                               "amount_twd": invoice["total_twd"]})
        assert paid["executed"]["state"] == "verified", paid
        await a.collection_done(case_id, receipt_id, invoice["total_twd"])
        return await a.reconcile(case_id, {"order_id": ready["order_id"]})

    out = agent.run(collect)
    assert float(out["simulated"]["derived"]["open_difference_twd"]) == 0
    assert out["simulated"]["approval_required"] is False and out["submitted"]["state"] == "approved"
    assert out["executed"]["state"] == "verified"
    assert agent.reconciliation_rows() == [(ready["order_id"], "closed", 0.0)]
