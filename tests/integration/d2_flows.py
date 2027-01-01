"""Scenario flows shared by the fake-agent tests and the owner demo (XAIOS-150): one code path.

Not a test module (pytest does not collect it). Each ``run_*`` function runs a whole scenario against the real MCP
server subprocesses in the data directory ``work`` and returns what the scenario produced.

The XAIOS-271 flows import step helpers from test modules inside the function, so the demo command does not load them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from fake_agent import BILLING, BOSS, FULFILL, PRODUCT, REPO, FakeAgent, tool

QTY, PRICE = 10000, 10.5  # 105,000 TWD, below the contract skip threshold
CONTRACT_QTY = 20000  # S01 as written in assurance/scenarios.yaml: 210,000 TWD, the contract step runs
SHORT_PRODUCT, SHORT_QTY, SHORT_PRICE = "P-SW-1201", 30000, 2.7  # S03: no stock, 81,000 TWD
ADDRESS = "台北市內湖區瑞光路100號"  # S01: C-1001
S04_ADDRESS = "新北市板橋區文化路200號"  # S04: C-1002 registered_address in the seed
CONTROLLER = "human:controller"
VERIFIER = "assurance-verifier"
S01_STEPS = ("inquiry", "quote", "contract", "order", "credit_check", "availability", "fulfillment", "shipment",
             "invoice", "receivable", "collection", "reconciliation", "revenue_recognition", "revenue_report")
# Decisions of skipped steps (rule R7): step, actor, summary, the fact paths of its skip_when.
CONTRACT_SKIPPED = ("contract", BOSS, "The quote amount is below the contract threshold; skipping the contract.",
                    ["case.quote.amount_twd"])
FULFILLMENT_SKIPPED = ("fulfillment", BOSS, "Stock was reserved in full, shortage is 0; skipping production.",
                       ["case.availability.shortage_qty"])


async def review_step(a: FakeAgent, case_id: str, step_id: str, finding: str) -> None:
    """The assurance verifier's independent review of a step (``verification: independent``), through the evidence server."""
    await a.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict="pass",
                  findings=[finding])


def scenario(scenario_id: str) -> dict[str, Any]:
    """One O2C scenario of assurance/scenarios.yaml, so its expected values are not copied into tests."""
    document = yaml.safe_load((REPO / "assurance" / "scenarios.yaml").read_text(encoding="utf-8"))
    return next(s for s in document["scenarios"] if s["id"] == scenario_id)


def finish_case(agent: FakeAgent, case_id: str, order_id: str, shipment_id: str,
                skipped: tuple[tuple[str, str, str, list[str]], ...]) -> dict[str, Any]:
    """From a released shipment to a closed case; ``skipped`` are the decisions of the skipped steps."""

    async def invoicing(a: FakeAgent) -> dict[str, Any]:
        a.advance_clock(26)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-12
        simulation = await a.invoice_simulate(case_id, order_id, {"order_id": order_id, "shipment_id": shipment_id})
        assert (await a.invoice_issue(case_id, simulation, "human:fin.mgr"))["executed"]["state"] == "verified"
        await review_step(a, case_id, "invoice", "the invoice equals the shipped quantity at the ordered price")
        [invoice] = await a.invoices_of(order_id)
        return {"invoice": invoice, "step": await a.invoiced_to_receivable(case_id, invoice)}

    ready = agent.run(invoicing)
    invoice = ready["invoice"]
    for command, args in (
        ("confirm-receipt", ("--shipment", shipment_id, "--operator", "demo-operator",
                             "--transaction-id", "T-RECEIPT-149")),
        ("customer-payment", ("--customer", agent.customer, "--amount", str(invoice["total_twd"]),
                              "--reference", invoice["invoice_no"])),
    ):
        done = tool(agent.env, "demo", "customer-input", command, *args)
        assert done.returncode == 0, done.stderr
    receipt_id = agent.payment_rows()["receipts"][0][0]

    async def closing(a: FakeAgent) -> dict[str, Any]:
        [receivable] = a.ar_items_of(invoice["id"])
        await a.receivable_done(ready["step"], case_id, receivable["open_twd"])
        paid = await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": invoice["id"],
                                               "amount_twd": invoice["total_twd"]})
        assert paid["executed"]["state"] == "verified", paid
        await a.collection_done(case_id, receipt_id, invoice["total_twd"])
        recognised = await a.revenue_simulate(case_id, {"invoice_id": invoice["id"], "period": "2026-12"})
        assert (await a.revenue_execute(case_id, recognised, CONTROLLER))["executed"]["state"] == "verified"
        await review_step(a, case_id, "revenue_recognition", "the revenue equals the invoice subtotal")
        assert (await a.reconcile(case_id, {"order_id": order_id}))["executed"]["state"] == "verified"
        report = await a.report_simulate(case_id, {"period": "2026-12", "case_id": case_id})
        published = (await a.report_execute(case_id, report, CONTROLLER))["executed"]
        assert published["state"] == "verified", published
        for step_id, actor, summary, refs in skipped:
            await a.decision_for(case_id, step_id, actor, summary, refs)
        await a.decision_for(case_id, "receivable", BILLING,
                             "The invoice is issued; waiting for the customer's payment, which arrived.")
        await a.report_done(case_id, published["erp_refs"]["document_id"], "2026-12")
        closed = await a.close_case(case_id)
        complete = {sid: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": sid})
                    for sid in S01_STEPS}
        order = (await a.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": order_id}))["document"]
        records, chain = await a.evidence(case_id)
        # An approval item exists for each action a person was asked about; automatic approvals have none.
        asked = (await a.ok("tracker", "search_items", {"type": "approval", "case_id": case_id,
                                                        "status": ["pending", "approved", "rejected", "expired"]}))["items"]
        approvals = [(await a.ok("gateway", "get_action", {"action_id": i["action_id"]}))["action"]["action_type"]
                     for i in asked]
        steps = (await a.ok("tracker", "get_case", {"case_id": case_id}))["steps"]
        return {"closed": closed, "complete": complete, "chain": chain, "records": records, "approvals": approvals,
                "steps": {s["step_id"]: s for s in steps}, "quote": (await a.quotations(case_id))[0], "order": order,
                "shipment": (await a.shipments_of(order_id))[0], "invoice": (await a.invoices_of(order_id))[0]}

    out = agent.run(closing)
    return {**out, "case_id": case_id, "agent": agent, "gl": agent.gl_rows(), "payment": agent.payment_rows(), "reports": agent.report_rows()}


def run_s01(work: Path) -> dict[str, Any]:
    agent = FakeAgent(work).for_customer("C-1001", QTY, "eom30")
    agent.trace_tools = True  # S01 closes the case: every call leaves its tool_call line, like the runtime hook
    agent.reset_erp()
    case_id = agent.create_case("S01 inquiry to closed")

    async def to_shipment(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        await review_step(a, case_id, "order", f"{order_id} equals the accepted quotation")
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        assert shipped["executed"]["state"] == "verified"
        return {"order_id": order_id, "shipment_id": shipped["executed"]["erp_refs"]["document_id"]}

    shipped = agent.run(to_shipment)
    return finish_case(agent, case_id, shipped["order_id"], shipped["shipment_id"],
                       (CONTRACT_SKIPPED, FULFILLMENT_SKIPPED))


def run_s01_contract(work: Path) -> dict[str, Any]:
    """S01 as written in assurance/scenarios.yaml: the order is made from the signed contract."""
    from test_contract_signature import (
        order_step,
        place_order,
        sent_contract,
        sign,
        simulate_order,
        wake_reason,
    )

    inquiry = scenario("S01_happy_path")["inquiry"]
    agent = FakeAgent(work).for_customer(inquiry["customer_id"], CONTRACT_QTY, "eom30")
    agent.trace_tools = True
    agent.reset_erp()
    case_id = agent.create_case("S01 with contract", {"raw_text": inquiry["text"], "channel": inquiry["channel"]})

    async def to_shipment(a: FakeAgent) -> dict[str, Any]:
        step, quote, contract_id = await sent_contract(a, case_id)
        await a.patch_facts(case_id, {"contract": {"id": contract_id}})
        await a.finish(step, "waiting", "waiting for the customer's signature", wake_on=["contract.signed"])
        woken = [wake_reason(a, case_id)]
        signed = sign(a, case_id, contract_id, "T-SIGN-271")
        assert signed.returncode == 0, signed.stderr
        woken.append(wake_reason(a, case_id))
        await a.finish(step, "in_progress", "woken by contract.signed")
        await a.claim(step)
        contract = (await a.ok("erp", "get_document", {"doc_type": "contract", "doc_id": contract_id}))["document"]
        step = await order_step(a, step, case_id, contract_id, signed_at=contract["signed_at"])
        earlier = await a.ok("erp", "search_documents", {"doc_type": "sales_order",
                                                         "filters": {"source_document_id": contract_id}})
        assert earlier["documents"] == []
        simulated = await simulate_order(a, case_id, step, quote, contract_id)
        order = await place_order(a, simulated)
        await a.patch_facts(case_id, {"order": {"id": order["id"], "amount_twd": order["amount_twd"],
                                                "payment_terms": order["payment_terms"], "requested_date": None}})
        await a.finish(step, "done", f"sales order {order['id']} created from {contract_id}")
        await review_step(a, case_id, "order", f"{order['id']} equals the signed contract")

        credit = await a.credit_submit(case_id, order["id"], "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": CONTRACT_QTY}]
        assert (await a.reserve_stock(case_id, order["id"], lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order["id"], lines, ADDRESS, CONTRACT_QTY)
        assert shipped["executed"]["state"] == "verified", shipped
        return {"order_id": order["id"], "shipment_id": shipped["executed"]["erp_refs"]["document_id"],
                "contract_id": contract_id, "woken": woken}

    before = agent.run(to_shipment)
    out = finish_case(agent, case_id, before["order_id"], before["shipment_id"], (FULFILLMENT_SKIPPED,))

    async def read_back(a: FakeAgent) -> dict[str, Any]:
        found = await a.ok("erp", "get_document", {"doc_type": "contract", "doc_id": before["contract_id"]})
        return found["document"]

    return {**out, "contract": agent.run(read_back), "woken": before["woken"],
            "ar": agent.ar_items_of(out["invoice"]["id"])}


def run_s03(work: Path) -> dict[str, Any]:
    """S03: nothing in stock, so the whole order is produced, completed by the plant and then shipped."""
    from test_contract_signature import wake_reason
    from test_o2c_contract_and_production import fulfillment_step, produce
    from test_production_completion import complete

    inquiry = scenario("S03_stock_shortage_triggers_production")["inquiry"]
    agent = FakeAgent(work).for_customer(inquiry["customer_id"], SHORT_QTY, "eom30")
    agent.product = SHORT_PRODUCT
    agent.trace_tools = True
    agent.reset_erp()
    case_id = agent.create_case("S03 production", {"raw_text": inquiry["text"], "channel": inquiry["channel"]})

    async def move(a: FakeAgent, step_id: str, to_status: str, note: str, **extra: Any) -> None:
        step = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", FULFILL, item_id=step["id"], to_status=to_status,
                      expected_version=step["version"], note=note, **extra)

    async def to_shipment(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, SHORT_PRICE)
        await review_step(a, case_id, "order", f"{order_id} equals the accepted quotation")
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")

        availability = await a.open_step(case_id, "availability")
        await a.write("tracker", "claim_item", FULFILL, item_id=availability["id"], lease_minutes=20)
        atp = await a.ok("erp", "get_atp", {"product_id": SHORT_PRODUCT, "qty": SHORT_QTY})
        reserved, shortage = int(atp["available_now"]), int(atp["shortage"])
        await a.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="availability",
                      summary=f"ATP shows {reserved} available and {shortage} short, so there is nothing to reserve.")
        step = await fulfillment_step(a, case_id, reserved, shortage, atp["earliest_date"])
        short = (await a.order_of(order_id))["shortage_qty"]
        simulated = await produce(a, case_id, step, order_id, SHORT_PRODUCT, int(short), atp["earliest_date"])
        assert simulated["state"] == "simulated", simulated
        await a.write("gateway", "submit_action", FULFILL, action_id=simulated["action_id"],
                      rationale="Produce the shortage of the order.")
        executed = await a.call("gateway", "execute_action",
                                {"actor": FULFILL, "run_id": "r-t", "action_id": simulated["action_id"]})
        assert executed.get("state") == "verified", executed
        production_id = executed["erp_refs"]["document_id"]
        await a.patch_facts(case_id, {"production": {"order_id": production_id}}, FULFILL)
        await move(a, "fulfillment", "waiting", "waiting for the plant", wake_on=["production.completed"])

        woken = [wake_reason(a, case_id)]
        done = complete(a, case_id, production_id)
        assert done.returncode == 0, done.stderr
        woken.append(wake_reason(a, case_id))
        await move(a, "fulfillment", "in_progress", "woken by production.completed")
        await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20)
        completed_order = await a.order_of(order_id)
        assert completed_order["shortage_qty"] == 0, completed_order  # the produced quantity is reserved for the order
        stock_completed = a.stock_of(SHORT_PRODUCT)
        [event] = (await a.ok("erp", "get_events", {"case_id": case_id, "types": ["production.completed"]}))["events"]
        await a.patch_facts(case_id, {"production": {"completed_at": event["occurred_at"]}}, FULFILL)
        await move(a, "fulfillment", "done", f"production order {production_id} completed, order reserved")

        lines = [{"product_id": SHORT_PRODUCT, "qty": SHORT_QTY}]
        shipped = await a.ship(case_id, order_id, lines, ADDRESS)
        assert shipped["executed"]["state"] == "verified", shipped
        return {"order_id": order_id, "shipment_id": shipped["executed"]["erp_refs"]["document_id"],
                "production_id": production_id, "woken": woken, "stock_completed": stock_completed}

    before = agent.run(to_shipment)
    out = finish_case(agent, case_id, before["order_id"], before["shipment_id"], (CONTRACT_SKIPPED,))

    async def read_back(a: FakeAgent) -> dict[str, Any]:
        found = await a.ok("erp", "get_document", {"doc_type": "production_order", "doc_id": before["production_id"]})
        return found["document"]

    from p2p_flows import sql

    return {**out, "production": agent.run(read_back), "woken": before["woken"],
            "stock_completed": before["stock_completed"], "stock": agent.stock_of(SHORT_PRODUCT),
            "work_orders": sql(agent, "SELECT id FROM production_orders"),
            "reservations": sql(agent, f"SELECT qty FROM reservations WHERE product_id = '{SHORT_PRODUCT}'")}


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
