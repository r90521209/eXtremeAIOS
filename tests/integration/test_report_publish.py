"""report.publish (XAIOS-160, D2-6b): the period revenue report is published and its total ties to the GL.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The chain is real up to revenue.recognize and the settlement steps the revenue_report step depends on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool
from test_revenue_recognize import ADDRESS, CONTROLLER, PRICE, PRODUCT, QTY


def test_report_publish_total_ties_to_gl(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("report publish")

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
        assert (await a.invoice_issue(case_id, simulation, "human:fin.mgr"))["executed"]["state"] == "verified"
        [invoice] = await a.invoices_of(order_id)
        step = await a.invoiced_to_receivable(case_id, invoice)
        return {"order_id": order_id, "invoice": invoice, "step": step,
                "shipment_id": shipped["executed"]["erp_refs"]["document_id"]}

    ready = agent.run(prepare)
    invoice = ready["invoice"]
    for command, args in (
        ("confirm-receipt", ("--shipment", ready["shipment_id"], "--operator", "demo-operator",
                             "--transaction-id", "T-RECEIPT-160")),
        ("customer-payment", ("--customer", "C-1001", "--amount", str(invoice["total_twd"]),
                              "--reference", invoice["invoice_no"])),
    ):
        done = tool(agent.env, "demo", "customer-input", command, *args)
        assert done.returncode == 0, done.stderr
    receipt_id = agent.payment_rows()["receipts"][0][0]

    async def publish(a: FakeAgent) -> dict[str, Any]:
        await a.receivable_done(ready["step"], case_id)
        paid = await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": invoice["id"],
                                               "amount_twd": invoice["total_twd"]})
        assert paid["executed"]["state"] == "verified", paid
        await a.collection_done(case_id, receipt_id, invoice["total_twd"])
        recognised = await a.revenue_simulate(case_id, {"invoice_id": invoice["id"], "period": "2026-12"})
        assert (await a.revenue_execute(case_id, recognised, CONTROLLER))["executed"]["state"] == "verified"
        assert (await a.reconcile(case_id, {"order_id": ready["order_id"]}))["executed"]["state"] == "verified"
        simulation = await a.report_simulate(case_id, {"period": "2026-12", "case_id": case_id})
        assert simulation["simulated"]["state"] == "simulated", simulation
        derived = simulation["simulated"]["derived"]
        assert float(derived["report_total_twd"]) == float(derived["gl_total_twd"]) == 105000.0
        return await a.report_execute(case_id, simulation, CONTROLLER)

    out = agent.run(publish)
    assert out["executed"]["state"] == "verified", out
    credit = sum(r[4] for r in agent.gl_rows() if r[1] == "2026-12" and r[2] == "4101")
    assert agent.report_rows() == [("2026-12", 105000.0, "published")]
    assert credit == 105000.0
