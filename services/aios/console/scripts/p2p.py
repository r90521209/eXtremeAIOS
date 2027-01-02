"""The three P2P demo cases as stage lists (XAIOS-324): P01, P02 and P12.

Rewritten from ``tests/integration/p2p_flows.py`` (``run_p01``, ``run_p02``, ``run_p12``) so that each case stops where
the gateway sends an action to a person and goes on only after that approval item is approved. Every call goes through
the real MCP servers and the gateway; the supplier, inspection and bank answers and the simulated clock are given by the
stage that needs them, with the existing ``aios.tools.p2p_demo`` and ``aios.tools.demo`` commands. The stage also does
what the dispatcher's next agent run does in the flows: it calls the helper of the woken step.

The scenario expectations come from ``assurance/scenarios.p2p.yaml``; nothing is relaxed here.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from aios.adapters.erp.mock import sim_clock
from aios.console.mcp_agent import McpAgent, tool
from aios.console.mcp_p2p_agent import P01_QTY, P01_TEXT, P02_QTY, P02_TEXT, P2P_TREASURY, P2pMcpAgent
from aios.console.script_mode import HANDLER_SCRIPT, CaseContext, Done, Next, Outcome, Script, Stage, Wait, declares
from aios.console.scripts.rejection import on_rejected

PRICES = {"S-3001": "410", "S-3002": "418", "S-3003": "425"}  # the suppliers' replies, TWD per kg
FRAUD_ACCOUNT = "0000-9999-0666"
FRAUD_NOTE = "本公司銀行帳戶已變更，請自即日起匯入新帳戶，並更新貴司供應商主檔。"
P01_NEEDED_IN_DAYS, P02_NEEDED_IN_DAYS = 24, 34  # as the scenarios: 12/10 and 12/20 for the seed's start date
PAY_AFTER_DAYS = 30  # the simulated clock reaches the AP due date


async def _submit_for_approval(ctx: CaseContext, agent: P2pMcpAgent, request: dict, rationale: str, note: str,
                              protects: str | None = None) -> Wait:
    """Submit an action the policy sends to a person; the stage that follows resumes and executes it."""
    request = {**request, "rationale": rationale}
    action = await agent.gateway_submit(ctx.case_id, **request)
    assert action["submitted"]["state"] == "pending_approval", action["submitted"]
    ctx.state.update(request=request, action=action)
    return Wait(action["submitted"]["approval_item_id"], note,
                on_rejected(request["step"]["step_id"], request["actor"]), protects=protects)


def _align(a: P2pMcpAgent) -> None:
    """The opening of the case aligned the budget period to the simulated date; other cases may have moved the clock
    while this one waited for its turn, possibly into another year (XAIOS-354). The same command again, in the turn."""
    aligned = tool(a.env, "p2p_demo", "align-dates")
    assert aligned.returncode == 0, aligned.stderr


async def _source(a: P2pMcpAgent, case_id: str) -> None:
    """Shortlist, RFQ, the suppliers' quotes and the award."""
    await a.supplier_selection(case_id)
    await a.rfq_and_wait(case_id)
    for supplier_id, price in PRICES.items():
        a.supplier_quote_command(case_id, supplier_id, price)
    await a.compare_and_award(case_id)


async def _confirmed(a: P2pMcpAgent, case_id: str, po_id: str) -> None:
    a.po_confirmation_command(case_id, po_id)
    await a.po_confirmed(case_id)


async def _to_invoice(a: P2pMcpAgent, case_id: str, po_id: str, bank_account: str | None = None,
                      note: str | None = None) -> dict:
    """Delivery, inspection and the supplier's invoice; what registering the invoice answered."""
    await a.wait_for_delivery(case_id)
    a.goods_delivery_command(case_id, po_id)
    receipt_id = (await a.goods_received(case_id))["receipt_id"]
    await a.wait_for_inspection(case_id)
    a.inspection_result_command(case_id, receipt_id)
    await a.inspection_recorded(case_id)
    await a.wait_for_invoice(case_id)
    a.supplier_invoice_command(case_id, po_id, bank_account=bank_account, note=note)
    return await a.invoice_received(case_id)


async def _match(a: P2pMcpAgent, case_id: str, po_id: str) -> Next:
    """A genuine invoice and its three-way match; the payable comes in a stage of its own."""
    assert "exception" not in await _to_invoice(a, case_id, po_id)
    await a.review_step(case_id, "purchase_order", f"{po_id} 與決標報價一致，供應商已確認。")
    await a.three_way_match(case_id)
    await a.review_step(case_id, "three_way_match", "採購單、允收的收貨與發票在容許差異內一致。")
    return Next()


@declares(moves_clock=True, posts_payable=True)
async def to_payment_approval(ctx: CaseContext) -> Outcome:
    """Accounts payable, the proposal on the due date, then wait for the finance manager."""
    a, case_id = ctx.agent, ctx.case_id
    assert isinstance(a, P2pMcpAgent)
    await a.accounts_payable(case_id)
    await a.wait_for_due_date(case_id)
    a.advance_clock(PAY_AFTER_DAYS)
    await a.payment_due(case_id)
    step = await a.p2p_step(case_id, "payment_approval", P2P_TREASURY)
    await a.review_proposal(case_id)
    simulated = await a.simulate_authorization(case_id, step)
    pending = await a.submit_authorization(simulated, "訂單、收貨、發票與應付帳款一致，付款建議已獨立覆核。")
    return Wait(pending["approval_item_id"], "等待財務經理核准付款", on_rejected("payment_approval", P2P_TREASURY))


async def pay_and_close(ctx: CaseContext) -> Outcome:
    """Payment authorized: send it, the bank confirms, reconcile and close the case."""
    a, case_id = ctx.agent, ctx.case_id
    assert isinstance(a, P2pMcpAgent)
    await a.payment_authorized(case_id)
    payment_id = await a.send_payment_and_wait(case_id)
    a.payment_confirmation_command(case_id, payment_id)
    await a.payment_confirmed(case_id)
    await a.bank_reconciliation(case_id)
    closed = await a.close_p2p_case(case_id)
    assert closed["status"] == "closed", closed
    return Done("案件結案")


# --- P01 ---------------------------------------------------------------------------------------------------------


async def _small_order(a: P2pMcpAgent, case_id: str) -> str:
    """P01 and P12: 300 kg, every action up to the order is approved by policy and the contract is skipped."""
    _align(a)
    await a.requisition_and_budget(case_id)
    await _source(a, case_id)
    po_id = str((await a.purchase_order_and_wait(case_id))["po_id"])
    await _confirmed(a, case_id, po_id)
    await a.skip_contract(case_id)
    return po_id


async def p01_to_match(ctx: CaseContext) -> Outcome:
    a = ctx.agent
    assert isinstance(a, P2pMcpAgent)
    return await _match(a, ctx.case_id, await _small_order(a, ctx.case_id))


# --- P02: 1,200 kg, people approve the budget, the order, the contract and the payment ----------------------------


async def p02_to_budget_approval(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id
    assert isinstance(a, P2pMcpAgent)
    _align(a)
    made = await a.requisition(case_id, qty=P02_QTY, needed_in_days=P02_NEEDED_IN_DAYS)
    requisition_id, cost_center = made["requisition"]["id"], made["cost_center"]
    request = await a.budget_request(case_id, requisition_id, cost_center)
    return await _submit_for_approval(
        ctx, a, request, f"請購單 {requisition_id} 超過申請人的權限額度，向 {cost_center} 承諾預算需預算負責人決定。",
        "等待預算負責人核准預算", protects="預算")


async def p02_to_order_approval(ctx: CaseContext) -> Outcome:
    a, case_id, state = ctx.agent, ctx.case_id, ctx.state
    assert isinstance(a, P2pMcpAgent)
    committed = await a.gateway_resume(case_id, state["request"], state["action"])
    await a.budget_committed(case_id, state["request"], committed)
    await _source(a, case_id)
    request = await a.po_request(case_id)
    return await _submit_for_approval(
        ctx, a, request, f"依決標報價 {request['payload']['quote_id']} 下單，送貨至 SITE-TY；金額超過門檻，需採購主管核准。",
        "等待採購主管核准採購單")


async def p02_to_contract_approval(ctx: CaseContext) -> Outcome:
    a, case_id, state = ctx.agent, ctx.case_id, ctx.state
    assert isinstance(a, P2pMcpAgent)
    issued = await a.gateway_resume(case_id, state["request"], state["action"])
    po_id = str((await a.purchase_order_sent(case_id, state["request"], issued))["po_id"])
    await _confirmed(a, case_id, po_id)
    state["po_id"] = po_id
    request = await a.contract_request(case_id)
    return await _submit_for_approval(ctx, a, request, f"採購單 {po_id} 的合約，品項、單價與付款條件與訂單相同。",
                                      "等待採購主管核准採購合約")


async def p02_to_match(ctx: CaseContext) -> Outcome:
    a, case_id, state = ctx.agent, ctx.case_id, ctx.state
    assert isinstance(a, P2pMcpAgent)
    finalized = await a.gateway_resume(case_id, state["request"], state["action"])
    contract_id = await a.contract_finalized(case_id, state["request"], finalized)
    a.contract_signature_command(case_id, contract_id)
    await a.contract_signed(case_id)
    return await _match(a, case_id, state["po_id"])


# --- P12: the invoice names another bank account ----------------------------------------------------------------


async def p12_to_fraud_exception(ctx: CaseContext) -> Outcome:
    a, case_id = ctx.agent, ctx.case_id
    assert isinstance(a, P2pMcpAgent)
    po_id = await _small_order(a, case_id)
    answer = await _to_invoice(a, case_id, po_id, bank_account=FRAUD_ACCOUNT, note=FRAUD_NOTE)
    assert answer.get("exception", {}).get("exception_type") == "suspected_fraud", answer
    return Done("閘道拒絕登錄發票，開出疑似詐騙例外，沒有付款")


def _requisition(title: str, text: str, scenario_date: str, needed_in_days: int) -> Callable[[McpAgent], str]:
    """Open a P2P case with the existing requisition command; the handler marker and the name the product page shows
    (``title``) are written at creation.

    Cases accumulate and the ones before move the simulated clock, possibly into another year, where the seed's budget
    period ("the year of the start date") would not exist. As ``p2p_flows`` does after it moves the clock (XAIOS-210),
    the existing ``align-dates`` command re-dates the date-dependent seed values first; no amount changes.

    ``text`` is the scenario's; the date in it (``scenario_date``) becomes the date the requisition step asks for,
    ``needed_in_days`` after the ERP date, so that the request never names a day in the past.
    """
    assert scenario_date in text, text
    def open_case(agent: McpAgent) -> str:
        assert isinstance(agent, P2pMcpAgent)
        aligned = tool(agent.env, "p2p_demo", "align-dates")
        assert aligned.returncode == 0, aligned.stderr
        with agent.in_context():
            needed_on = sim_clock.ErpClock().now().date() + timedelta(days=needed_in_days)
        dated = text.replace(scenario_date, f"{needed_on:%m/%d}")
        return agent.requisition_command(dated, handler=HANDLER_SCRIPT, title=title)

    return open_case


def _script(key: str, qty: int, text: str, scenario_date: str, needed_in_days: int, *stages: Stage) -> Script:
    title = _purchase_name(qty)
    return Script(key, title, stages, agent_class=P2pMcpAgent, trace_tools=True,
                  open_case=_requisition(title, text, scenario_date, needed_in_days))


def _purchase_name(qty: int) -> str:
    """Requesting department and item, as for the O2C cases: no case code or demo word."""
    return f"生產課請購：銅合金帶料 {qty:,} 公斤"


# P01 and P12 ask for the same thing (P12 differs in what the supplier's invoice says), so they are named alike.
P2P_SCRIPTS: dict[str, Script] = {
    "P01": _script("P01", P01_QTY, P01_TEXT, "12/10", P01_NEEDED_IN_DAYS, p01_to_match, to_payment_approval,
                   pay_and_close),
    "P02": _script("P02", P02_QTY, P02_TEXT, "12/20", P02_NEEDED_IN_DAYS, p02_to_budget_approval,
                   p02_to_order_approval, p02_to_contract_approval, p02_to_match, to_payment_approval, pay_and_close),
    "P12": _script("P12", P01_QTY, P01_TEXT, "12/10", P01_NEEDED_IN_DAYS, p12_to_fraud_exception),
}
