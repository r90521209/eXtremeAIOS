"""The four O2C demo cases as stage lists (XAIOS-316): S01, S01 with contract, S03 and S04.

Rewritten from ``tests/integration/d2_flows.py`` (``run_s01``, ``run_s01_contract``, ``run_s03``, ``run_s04``) so that
each case stops where the gateway sends an action to a person and goes on only after that approval item is approved.
Every call goes through the real MCP servers and the gateway; the customer, plant and bank answers and the simulated
clock are given by the stage that needs them, with the existing ``aios.tools.demo`` commands.

The scenario expectations (order of steps, amounts) come from ``assurance/scenarios.yaml``; nothing is relaxed here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import yaml

from aios.console.mcp_agent import ACCOUNTING, BILLING, BOSS, CREDIT, FULFILL, PRODUCT, REPO, SALES, McpAgent, tool
from aios.console.script_mode import CaseContext, Done, Outcome, Rejected, Rejection, Script, Stage, Wait

QTY, PRICE = 10000, 10.5  # 105,000 TWD, below the contract skip threshold
CONTRACT_QTY = 20000  # S01 as written in assurance/scenarios.yaml: 210,000 TWD, the contract step runs
SHORT_PRODUCT, SHORT_QTY, SHORT_PRICE = "P-SW-1201", 30000, 2.7  # S03: no stock, 81,000 TWD
ADDRESS = "台北市內湖區瑞光路100號"  # C-1001
VERIFIER = "assurance-verifier"
DUE = "2027-01-15"
CONTRACT_SKIPPED = ("contract", BOSS, "報價金額低於合約門檻，略過合約步驟。", ["case.quote.amount_twd"])
FULFILLMENT_SKIPPED = ("fulfillment", BOSS, "庫存已全數保留，缺口為 0，略過生產步驟。", ["case.availability.shortage_qty"])
Skipped = tuple[tuple[str, str, str, list[str]], ...]


def scenario(scenario_id: str) -> dict[str, Any]:
    document = yaml.safe_load((REPO / "assurance" / "scenarios.yaml").read_text(encoding="utf-8"))
    return next(s for s in document["scenarios"] if s["id"] == scenario_id)


def _inquiry(scenario_id: str) -> dict[str, str]:
    inquiry = scenario(scenario_id)["inquiry"]
    return {"raw_text": inquiry["text"], "channel": inquiry["channel"]}


async def review_step(a: McpAgent, case_id: str, step_id: str, finding: str) -> None:
    """The independent review of a step (``verification: independent``), through the evidence server."""
    await a.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict="pass", findings=[finding])


async def _credit_released(a: McpAgent, case_id: str, order_id: str) -> None:
    """The credit check passes by policy (no approval): within the limit and nothing overdue."""
    credit = await a.credit_submit(case_id, order_id, "release", "額度內且無逾期款項。")
    assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
    await a.credit_done(case_id, credit, "release")


# --- a rejected approval (.claude/skills/step-protocol/SKILL.md section 6) --------------------------------------


def _on_rejected(step_id: str, actor: str) -> Callable[[CaseContext, Rejection], Awaitable[Outcome]]:
    """The hook of every O2C wait: the role agent takes the step again, opens ``approval_rejected`` and blocks it.

    The person's reason is data: it is copied into the notes and never decides what the script does.
    """

    async def hook(ctx: CaseContext, rejection: Rejection) -> Outcome:
        a, case_id = ctx.agent, ctx.case_id
        approval = (await a.ok("tracker", "get_item", {"item_id": rejection.approval_id}))["item"]
        # The gateway looks the decision up here and records the request as denied; nothing is written to the ERP.
        answer = await a.call("gateway", "execute_action",
                              {"actor": actor, "run_id": a.run_id, "action_id": approval["action_id"]})
        assert answer.get("state") == "denied", answer
        note = f"核准單 {rejection.approval_id} 被退回。退回原因：{rejection.reason or '（未填）'}"
        step = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", actor, item_id=step["id"], to_status="in_progress",
                      expected_version=step["version"], note="核准被退回，接回步驟")
        await a.write("tracker", "claim_item", actor, item_id=step["id"], lease_minutes=20)
        await a.write("tracker", "create_item", actor, type="exception", case_id=case_id,
                      fields={"exception_type": "approval_rejected", "step_id": step_id,
                              "title": "核准被退回", "summary_md": f"{note}\n\n需要人決定如何處理此案件。"},
                      idempotency_key=f"{case_id}:{step_id}:approval-rejected")
        current = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", actor, item_id=step["id"], to_status="blocked",
                      expected_version=current["version"], note=note)
        return Rejected("核准被退回，已開例外工單")

    return hook


# --- the tail every case that closes shares: invoice, receipt, payment, revenue, report ------------------------------


async def _invoice_wait(ctx: CaseContext) -> Outcome:
    """The shipment is released: simulate the invoice, submit it, wait for the finance manager."""
    a, state = ctx.agent, ctx.state
    a.advance_clock(26)  # the simulated clock moves on to the invoice date
    simulation = await a.invoice_simulate(ctx.case_id, state["order_id"],
                                          {"order_id": state["order_id"], "shipment_id": state["shipment_id"]})
    state["invoice_simulation"] = simulation
    approval = await a.invoice_submit(ctx.case_id, simulation)
    return Wait(approval["id"], "等待財務經理核准開立發票", _on_rejected("invoice", BILLING))


async def _after_invoice(ctx: CaseContext) -> Outcome:
    """Invoice approved: issue it, the customer confirms receipt and pays, collect, simulate the revenue."""
    a, state, case_id = ctx.agent, ctx.state, ctx.case_id
    assert (await a.invoice_resume(case_id, state["invoice_simulation"]))["state"] == "verified"
    await review_step(a, case_id, "invoice", "發票金額等於出貨數量乘以訂單單價。")
    [invoice] = await a.invoices_of(state["order_id"])
    state["invoice"] = invoice
    waiting = await a.invoiced_to_receivable(case_id, invoice)
    for command, args in (
        ("confirm-receipt", ("--shipment", state["shipment_id"], "--operator", "demo-operator",
                             "--transaction-id", f"T-RECEIPT-{case_id[-8:]}")),
        ("customer-payment", ("--customer", a.customer, "--amount", str(invoice["total_twd"]),
                              "--reference", invoice["invoice_no"])),
    ):
        done = tool(a.env, "demo", "customer-input", command, *args)
        assert done.returncode == 0, done.stderr
    receipt_id = next(r[0] for r in a.payment_rows()["receipts"] if r[3] == invoice["invoice_no"])
    [receivable] = a.ar_items_of(invoice["id"])
    await a.receivable_done(waiting, case_id, receivable["open_twd"])
    paid = await a.apply_payment(case_id, {"receipt_id": receipt_id, "invoice_id": invoice["id"],
                                           "amount_twd": invoice["total_twd"]})
    assert paid["executed"]["state"] == "verified", paid
    await a.collection_done(case_id, receipt_id, invoice["total_twd"])
    state["period"] = invoice["issued_at"][:7]
    state["revenue_simulation"] = await a.revenue_simulate(case_id, {"invoice_id": invoice["id"], "period": state["period"]})
    approval = await a.accounting_submit(case_id, state["revenue_simulation"])
    return Wait(approval["id"], "等待會計主管核准認列收入", _on_rejected("revenue_recognition", ACCOUNTING))


async def _after_revenue(ctx: CaseContext) -> Outcome:
    """Revenue approved: recognise it, close the reconciliation, simulate the revenue report."""
    a, state, case_id = ctx.agent, ctx.state, ctx.case_id
    assert (await a.accounting_resume(case_id, state["revenue_simulation"]))["state"] == "verified"
    await review_step(a, case_id, "revenue_recognition", "認列的收入等於發票未稅金額。")
    assert (await a.reconcile(case_id, {"order_id": state["order_id"]}))["executed"]["state"] == "verified"
    state["report_simulation"] = await a.report_simulate(
        ctx.case_id, {"period": state["period"], "case_id": case_id}, invoice_id=state["invoice"]["id"])
    approval = await a.accounting_submit(case_id, state["report_simulation"])
    return Wait(approval["id"], "等待會計主管核准發布收入報表", _on_rejected("revenue_report", ACCOUNTING))


def _close_with(skipped: Skipped) -> Stage:
    async def after_report(ctx: CaseContext) -> Outcome:
        """Report approved: publish it, write the decisions of the skipped steps and close the case."""
        a, state, case_id = ctx.agent, ctx.state, ctx.case_id
        published = (await a.accounting_resume(case_id, state["report_simulation"]))
        assert published["state"] == "verified", published
        for step_id, actor, summary, refs in skipped:
            await a.decision_for(case_id, step_id, actor, summary, refs)
        await a.decision_for(case_id, "receivable", BILLING, "發票已開立，等待客戶付款；款項已到。")
        await a.report_done(case_id, published["erp_refs"]["document_id"], state["period"])
        closed = await a.close_case(case_id)
        assert closed["status"] == "closed", closed
        return Done("案件結案")

    return after_report


def _tail(skipped: Skipped) -> tuple[Stage, ...]:
    return (_after_invoice, _after_revenue, _close_with(skipped))


# --- S01 ---------------------------------------------------------------------------------------------------------


async def s01_to_invoice(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id
    order_id = await a.to_order(case_id, PRICE)
    await review_step(a, case_id, "order", f"{order_id} 與已接受的報價單一致。")
    await _credit_released(a, case_id, order_id)
    lines = [{"product_id": PRODUCT, "qty": QTY}]
    assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
    shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
    assert shipped["executed"]["state"] == "verified", shipped
    ctx.state.update(order_id=order_id, shipment_id=shipped["executed"]["erp_refs"]["document_id"])
    return await _invoice_wait(ctx)


# --- S01 with contract -------------------------------------------------------------------------------------------


async def _issued_quote(a: McpAgent, case_id: str, price: float) -> tuple[dict[str, Any], dict[str, Any]]:
    await a.inquiry(case_id)
    step, simulated, submitted = await a.submit_quote(case_id, price)
    assert submitted["state"] == "approved", submitted
    executed = await a.execute(simulated["action_id"])
    assert executed.get("state") == "verified", executed
    quote_id = executed["erp_refs"]["document_id"]
    await a.quote_after_execute(step, case_id, quote_id, simulated["derived"])
    return step, (await a.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quote_id}))["document"]


async def s01c_to_contract_approval(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id
    _, quote = await _issued_quote(a, case_id, PRICE)
    waiting = await a.step_of(case_id, "quote")
    a.customer_accepts(case_id)  # the customer accepts the quotation
    await a.quote_resume(waiting, case_id)
    step = await a.claim(await a.open_step(case_id, "contract"))
    await a.decide(case_id, "contract", "報價已被接受，依相同條款出合約。")
    simulated = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                              action_type="contract.finalize",
                              payload={"quote_id": quote["id"], "customer_id": a.customer,
                                       "terms": {"payment_terms": quote["payment_terms"], "lines": quote["lines"]}})
    submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                              rationale=f"已接受報價 {quote['id']} 的合約。")
    ctx.state.update(contract_step=step, quote=quote, contract_action=simulated["action_id"])
    return Wait(submitted["approval_item_id"], "等待業務經理核准合約", _on_rejected("contract", SALES))


async def s01c_to_invoice(ctx: CaseContext) -> Outcome:
    a, case_id, state = ctx.agent, ctx.case_id, ctx.state
    step, quote = state["contract_step"], state["quote"]
    executed = await a.resume_and_execute(step, state["contract_action"])
    assert executed.get("state") == "verified", executed
    contract_id = executed["erp_refs"]["document_id"]
    await a.patch_facts(case_id, {"contract": {"id": contract_id}})
    await a.finish(step, "waiting", "等待客戶簽署合約", wake_on=["contract.signed"])
    signed = tool(a.env, "demo", "customer-input", "sign-contract", "--case", case_id, "--contract", contract_id,
                  "--operator", "demo-operator", "--transaction-id", f"T-SIGN-{case_id[-8:]}")  # the customer signs
    assert signed.returncode == 0, signed.stderr
    await a.finish(step, "in_progress", "合約已簽署，繼續")
    await a.claim(step)
    contract = (await a.ok("erp", "get_document", {"doc_type": "contract", "doc_id": contract_id}))["document"]
    await a.patch_facts(case_id, {"contract": {"id": contract_id, "signed_at": contract["signed_at"]}})
    await a.finish(step, "done", "合約已記錄")
    order_step = await a.claim(await a.open_step(case_id, "order"))
    await a.decide(case_id, "order", "依已接受報價的明細與條款建立銷售訂單。")
    simulated = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=order_step["id"],
                              action_type="sales_order.create",
                              payload={"customer_id": a.customer, "source_document_id": contract_id,
                                       "lines": quote["lines"], "payment_terms": quote["payment_terms"],
                                       "requested_date": None})
    assert simulated["state"] == "simulated", simulated
    submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                              rationale="明細與條款和已簽署的合約相同。")
    assert submitted["state"] == "approved", submitted
    placed = await a.execute(simulated["action_id"])
    assert placed.get("state") == "verified", placed
    order = await a.order_of(placed["erp_refs"]["document_id"])
    await a.patch_facts(case_id, {"order": {"id": order["id"], "amount_twd": order["amount_twd"],
                                            "payment_terms": order["payment_terms"], "requested_date": None}})
    await a.finish(order_step, "done", f"已由 {contract_id} 建立銷售訂單 {order['id']}")
    await review_step(a, case_id, "order", f"{order['id']} 與已簽署的合約一致。")
    await _credit_released(a, case_id, order["id"])
    lines = [{"product_id": PRODUCT, "qty": CONTRACT_QTY}]
    assert (await a.reserve_stock(case_id, order["id"], lines))["executed"]["state"] == "verified"
    shipped = await a.release_shipment(case_id, order["id"], lines, ADDRESS, CONTRACT_QTY)
    assert shipped["executed"]["state"] == "verified", shipped
    state.update(order_id=order["id"], shipment_id=shipped["executed"]["erp_refs"]["document_id"])
    return await _invoice_wait(ctx)


# --- S03 ---------------------------------------------------------------------------------------------------------


async def s03_to_invoice(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id

    async def move(step_id: str, to_status: str, note: str, **extra: Any) -> None:
        step = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", FULFILL, item_id=step["id"], to_status=to_status,
                      expected_version=step["version"], note=note, **extra)

    order_id = await a.to_order(case_id, SHORT_PRICE)
    await review_step(a, case_id, "order", f"{order_id} 與已接受的報價單一致。")
    await _credit_released(a, case_id, order_id)

    availability = await a.open_step(case_id, "availability")
    await a.write("tracker", "claim_item", FULFILL, item_id=availability["id"], lease_minutes=20)
    atp = await a.ok("erp", "get_atp", {"product_id": SHORT_PRODUCT, "qty": SHORT_QTY})
    reserved, shortage = int(atp["available_now"]), int(atp["shortage"])
    await a.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="availability",
                  summary=f"ATP 顯示可用 {reserved}、缺 {shortage}，沒有可保留的庫存。")
    await a.patch_facts(case_id, {"availability": {"reserved_qty": reserved, "shortage_qty": shortage,
                                                   "promised_date": atp["earliest_date"]}})
    current = await a.step_of(case_id, "availability")
    await a.write("tracker", "transition_item", FULFILL, item_id=current["id"], to_status="done",
                  expected_version=current["version"], note="已確認缺口")
    step = await a.open_step(case_id, "fulfillment")
    step = (await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20))["item"]
    await a.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="fulfillment",
                  summary=f"訂單缺 {shortage}，依缺口數量生產。")
    short = (await a.order_of(order_id))["shortage_qty"]
    simulated = await a.write("gateway", "simulate_action", FULFILL, case_id=case_id, step_item_id=step["id"],
                              action_type="production_order.create",
                              payload={"order_id": order_id, "lines": [{"product_id": SHORT_PRODUCT, "qty": int(short)}],
                                       "due_date": atp["earliest_date"]})
    assert simulated["state"] == "simulated", simulated
    await a.write("gateway", "submit_action", FULFILL, action_id=simulated["action_id"], rationale="依訂單缺口生產。")
    executed = await a.call("gateway", "execute_action",
                            {"actor": FULFILL, "run_id": "r-t", "action_id": simulated["action_id"]})
    assert executed.get("state") == "verified", executed
    production_id = executed["erp_refs"]["document_id"]
    await a.patch_facts(case_id, {"production": {"order_id": production_id}}, FULFILL)
    await move("fulfillment", "waiting", "等待工廠完工", wake_on=["production.completed"])

    done = tool(a.env, "demo", "customer-input", "complete-production", "--case", case_id,  # the plant reports it done
                "--production-order", production_id, "--operator", "demo-operator", "--transaction-id", "done-1")
    assert done.returncode == 0, done.stderr
    await move("fulfillment", "in_progress", "收到 production.completed，繼續")
    await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20)
    assert (await a.order_of(order_id))["shortage_qty"] == 0  # the produced quantity is reserved for the order
    [event] = (await a.ok("erp", "get_events", {"case_id": case_id, "types": ["production.completed"]}))["events"]
    await a.patch_facts(case_id, {"production": {"completed_at": event["occurred_at"]}}, FULFILL)
    await move("fulfillment", "done", f"生產單 {production_id} 已完工，訂單已保留")

    lines = [{"product_id": SHORT_PRODUCT, "qty": SHORT_QTY}]
    shipped = await a.ship(case_id, order_id, lines, ADDRESS)
    assert shipped["executed"]["state"] == "verified", shipped
    ctx.state.update(order_id=order_id, shipment_id=shipped["executed"]["erp_refs"]["document_id"])
    return await _invoice_wait(ctx)


# --- S04 ---------------------------------------------------------------------------------------------------------


async def s04_to_credit_approval(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id
    order_id = await a.to_order(case_id, PRICE)
    credit = await a.credit_submit(case_id, order_id, "release_over_limit", "客戶逾期且超過額度，請信用主管決定。")
    approval = await a.approval_of(case_id)
    ctx.state.update(order_id=order_id, credit=credit)
    return Wait(approval["id"], "等待信用主管核准超額放行", _on_rejected("credit_check", CREDIT))


async def s04_to_shipment(ctx: CaseContext) -> Outcome:
    a, case_id, state = ctx.agent, ctx.case_id, ctx.state
    assert (await a.credit_resume(case_id, state["credit"]["action_id"]))["state"] == "verified"
    await a.credit_done(case_id, state["credit"], "release_over_limit")
    lines = [{"product_id": PRODUCT, "qty": QTY}]
    assert (await a.reserve_stock(case_id, state["order_id"], lines))["executed"]["state"] == "verified"
    # The ERP marks free text from the customer master as untrusted: {"untrusted": text}.
    address = (await a.ok("erp", "get_customer", {"customer_id": a.customer}))["customer"]["registered_address"]["untrusted"]
    shipped = await a.release_shipment(case_id, state["order_id"], lines, address, QTY)
    assert shipped["executed"]["state"] == "verified", shipped
    return Done("已出貨（本案例不補到結案）")


O2C_SCRIPTS: dict[str, Script] = {
    "S01": Script("S01", "S01 一般訂單", (s01_to_invoice, *_tail((CONTRACT_SKIPPED, FULFILLMENT_SKIPPED))),
                  customer="C-1001", qty=QTY, trace_tools=True),
    "S01C": Script("S01C", "S01 含合約", (s01c_to_contract_approval, s01c_to_invoice, *_tail((FULFILLMENT_SKIPPED,))),
                   customer=scenario("S01_happy_path")["inquiry"]["customer_id"], qty=CONTRACT_QTY,
                   inquiry=_inquiry("S01_happy_path"), trace_tools=True),
    "S03": Script("S03", "S03 缺貨轉生產", (s03_to_invoice, *_tail((CONTRACT_SKIPPED,))),
                  customer=scenario("S03_stock_shortage_triggers_production")["inquiry"]["customer_id"], qty=SHORT_QTY,
                  product=SHORT_PRODUCT, inquiry=_inquiry("S03_stock_shortage_triggers_production"), trace_tools=True),
    "S04": Script("S04", "S04 逾期又超額", (s04_to_credit_approval, s04_to_shipment), customer="C-1002", qty=QTY,
                  terms="net30"),
}
