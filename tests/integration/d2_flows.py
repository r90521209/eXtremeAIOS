"""Scenario flows shared by the S01/S04 fake-agent tests and the owner demo (XAIOS-150): one code path.

Not a test module (pytest does not collect it). Each function runs a whole scenario against the real MCP server
subprocesses in the data directory ``work`` and returns what the scenario produced.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import BILLING, BOSS, PRODUCT, FakeAgent, tool

QTY, PRICE = 10000, 10.5  # 105,000 TWD, below the contract skip threshold
ADDRESS = "台北市內湖區瑞光路100號"  # S01: C-1001
S04_ADDRESS = "新北市板橋區文化路200號"  # S04: C-1002 registered_address in the seed
CONTROLLER = "human:controller"
VERIFIER = "assurance-verifier"
S01_STEPS = ("inquiry", "quote", "contract", "order", "credit_check", "availability", "fulfillment", "shipment",
             "invoice", "receivable", "collection", "reconciliation", "revenue_recognition", "revenue_report")


async def review_step(a: FakeAgent, case_id: str, step_id: str, finding: str) -> None:
    """The assurance verifier's independent review of a step (``verification: independent``), through the evidence server."""
    await a.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict="pass",
                  findings=[finding])


def run_s01(work: Path) -> dict[str, Any]:
    agent = FakeAgent(work).for_customer("C-1001", QTY, "eom30")
    agent.trace_tools = True  # S01 closes the case: every call leaves its tool_call line, like the runtime hook
    agent.reset_erp()
    case_id = agent.create_case("S01 inquiry to closed")

    async def first(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        await review_step(a, case_id, "order", f"{order_id} equals the accepted quotation")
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
        await review_step(a, case_id, "invoice", "the invoice equals the shipped quantity at the ordered price")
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
        await review_step(a, case_id, "revenue_recognition", "the revenue equals the invoice subtotal")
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
                    for sid in S01_STEPS}
        order = (await a.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": ready["order_id"]}))["document"]
        records, chain = await a.evidence(case_id)
        return {"closed": closed, "complete": complete, "chain": chain, "records": records,
                "quote": (await a.quotations(case_id))[0], "order": order,
                "shipment": (await a.shipments_of(ready["order_id"]))[0], "invoice": (await a.invoices_of(ready["order_id"]))[0]}

    out = agent.run(second)
    return {**out, "case_id": case_id, "gl": agent.gl_rows(), "payment": agent.payment_rows(), "reports": agent.report_rows()}


def run_s04(work: Path) -> dict[str, Any]:
    agent = FakeAgent(work).for_customer("C-1002", QTY, "net30")
    agent.reset_erp()
    case_id = agent.create_case("S04 credit approval then shipment")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        credit = await a.credit_submit(case_id, order_id, "release_over_limit",
                                       "Customer is overdue and over the limit; asking the credit manager.")
        approval = await a.approval_of(case_id)
        early = await a.credit_execute(credit["action_id"])
        notes: dict[str, Any] = {"approval": approval, "early": early, "order_early": await a.order_of(order_id)}
        a.approve(approval["id"], "human:credit.mgr")
        assert (await a.credit_resume(case_id, credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release_over_limit")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        # The ERP marks free text from the customer master as untrusted: {"untrusted": text}.
        address = (await a.ok("erp", "get_customer", {"customer_id": "C-1002"}))["customer"]["registered_address"]["untrusted"]
        shipped = await a.release_shipment(case_id, order_id, lines, address, QTY)
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        complete = {sid: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": sid})
                    for sid in ("quote", "order", "credit_check", "availability")}
        notes.update(order=await a.order_of(order_id), shipped=shipped, address=address,
                     steps={s["step_id"]: s for s in case["steps"]},
                     shipments=await a.shipments_of(order_id), complete=complete)
        notes["records"], notes["chain"] = await a.evidence(case_id)
        return notes

    out = agent.run(script)
    out["case_id"] = case_id
    return out
