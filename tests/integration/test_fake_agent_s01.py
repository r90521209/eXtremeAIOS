"""Fake agent, scenario S01 (XAIOS-149, D2-7): inquiry to a closed case, 10,000 pcs at 10.5 (XAIOS-156 B).

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The contract step is skipped (105,000 is below the threshold); assurance/scenarios.yaml S01 is unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest
from fake_agent import BILLING, BOSS, FakeAgent, tool
from test_revenue_recognize import ADDRESS, CONTROLLER, PRICE, PRODUCT, QTY

STEPS = ("inquiry", "quote", "contract", "order", "credit_check", "availability", "fulfillment", "shipment",
         "invoice", "receivable", "collection", "reconciliation", "revenue_recognition", "revenue_report")


@pytest.fixture(scope="module")
def s01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = FakeAgent(tmp_path_factory.mktemp("s01")).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("S01 inquiry to closed")

    async def first(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        assert shipped["executed"]["state"] == "verified"
        a.advance_clock(26)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-12
        shipment_id = shipped["executed"]["erp_refs"]["document_id"]
        simulation = await a.invoice_simulate(case_id, order_id, {"order_id": order_id, "shipment_id": shipment_id})
        assert (await a.invoice_issue(case_id, simulation, "human:fin.mgr"))["executed"]["state"] == "verified"
        [invoice] = await a.invoices_of(order_id)
        return {"order_id": order_id, "invoice": invoice, "shipment_id": shipment_id,
                "step": await a.invoiced_to_receivable(case_id, invoice)}

    ready = agent.run(first)
    invoice = ready["invoice"]
    for command, args in (
        ("confirm-receipt", ("--shipment", ready["shipment_id"], "--operator", "demo-operator",
                             "--transaction-id", "T-RECEIPT-149")),
        ("customer-payment", ("--customer", "C-1001", "--amount", str(invoice["total_twd"]),
                              "--reference", invoice["invoice_no"])),
    ):
        done = tool(agent.env, "demo", "customer-input", command, *args)
        assert done.returncode == 0, done.stderr
    receipt_id = agent.payment_rows()["receipts"][0][0]

    async def second(a: FakeAgent) -> dict[str, Any]:
        await a.receivable_done(ready["step"], case_id)
        paid = await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": invoice["id"],
                                               "amount_twd": invoice["total_twd"]})
        assert paid["executed"]["state"] == "verified", paid
        await a.collection_done(case_id, receipt_id, invoice["total_twd"])
        recognised = await a.revenue_simulate(case_id, {"invoice_id": invoice["id"], "period": "2026-12"})
        assert (await a.revenue_execute(case_id, recognised, CONTROLLER))["executed"]["state"] == "verified"
        assert (await a.reconcile(case_id, {"order_id": ready["order_id"]}))["executed"]["state"] == "verified"
        report = await a.report_simulate(case_id, {"period": "2026-12", "case_id": case_id})
        published = (await a.report_execute(case_id, report, CONTROLLER))["executed"]
        assert published["state"] == "verified", published
        for step_id, actor, summary, refs in (
            ("contract", BOSS, "The quote amount is 105,000, below the contract threshold; skipping the contract.",
             ["case.quote.amount_twd"]),
            ("fulfillment", BOSS, "Stock was reserved in full, shortage is 0; skipping production.",
             ["case.availability.shortage_qty"]),
            ("receivable", BILLING, "The invoice is issued; waiting for the customer's payment, which arrived.", None),
        ):
            await a.decision_for(case_id, step_id, actor, summary, refs)
        await a.report_done(case_id, published["erp_refs"]["document_id"], "2026-12")
        closed = await a.close_case(case_id)
        complete = {sid: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": sid})
                    for sid in STEPS}
        order = (await a.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": ready["order_id"]}))["document"]
        return {"closed": closed, "complete": complete, "chain": (await a.evidence(case_id))[1],
                "quote": (await a.quotations(case_id))[0], "order": order,
                "shipment": (await a.shipments_of(ready["order_id"]))[0], "invoice": (await a.invoices_of(ready["order_id"]))[0]}

    out = agent.run(second)
    return {**out, "gl": agent.gl_rows(), "payment": agent.payment_rows(), "reports": agent.report_rows()}


def test_s01_runs_to_closed(s01: dict[str, Any]) -> None:
    assert s01["closed"]["status"] == "closed"
    # R5 (tool_call records from the runtime hooks) and R6 (independent review) are runtime rules; all others must hold.
    gaps = {sid: sorted({m["rule"] for m in r["missing"]} - {"R5", "R6"}) for sid, r in s01["complete"].items()}
    assert gaps == {sid: [] for sid in STEPS}, s01["complete"]
    assert s01["chain"]["ok"] is True


def test_s01_erp_documents_agree(s01: dict[str, Any]) -> None:
    quote, order, shipment, invoice = s01["quote"], s01["order"], s01["shipment"], s01["invoice"]
    receipt, = s01["payment"]["receipts"]
    # Shipment and invoice carry no customer field: they belong to C-1001 through the order they reference.
    assert quote["customer_id"] == order["customer_id"] == receipt[1] == "C-1001"
    assert order["source_document_id"] == quote["id"]
    assert shipment["order_id"] == invoice["order_id"] == order["id"] and invoice["shipment_id"] == shipment["id"]
    assert receipt[3] == invoice["invoice_no"] and s01["payment"]["applications"] == [(receipt[0], invoice["id"], 110250.0)]
    assert (invoice["subtotal_twd"], invoice["tax_twd"], invoice["total_twd"], receipt[2]) == (105000.0, 5250.0, 110250.0, 110250.0)
    assert {r[5] for r in s01["gl"]} == {invoice["id"]}
    assert sorted((r[2], r[3], r[4]) for r in s01["gl"]) == [("1191", 105000.0, 0.0), ("4101", 0.0, 105000.0)]
    assert s01["reports"] == [("2026-12", 105000.0, "published")]
