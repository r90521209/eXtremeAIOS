"""PA-6 (XAIOS-185, Epic XAIOS-179): payment proposal, human authorization, execution and bank reconciliation.

One test per acceptance criterion (D45), all reading the one P01 run of the module-scoped fixture, which continues
from PA-5: the AP item waits for its due date (the simulated clock is advanced, the real dispatcher wakes the case),
the proposal is reviewed, authorized by the finance manager and executed, the bank's confirmation is entered by human
command and the reconciliation is closed. While the authorization is pending, ``supplier_payment.execute`` is tried
on a copy of the data directory whose execution step was opened behind the orchestrator's back, so that the gateway's
own refusal is seen and the run stays untouched. Temporary data directories, no fixed ports.
"""

from __future__ import annotations

import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import sim_clock
from aios.adapters.tracker.local import LocalTrackerAdapter
from p2p_agent import P2P_TREASURY, P2pAgent
from test_p2p_invoice_match_ap import _sql, _through_inspection
from test_p2p_receipt_inspection import _dispatch_once

ACCOUNT = "0000-1111-0001"
APPROVER = "human:fin.mgr"


async def _attempt_early_execution(a: P2pAgent, case_id: str, step_id: str) -> dict[str, Any]:
    """Simulate, submit and execute supplier_payment.execute before anybody authorized the payment."""
    proposal_id = (await a.case_of(case_id))["facts"]["payment"]["proposal_id"]
    simulated = await a.write("gateway", "simulate_action", P2P_TREASURY, case_id=case_id, step_item_id=step_id,
                              action_type="supplier_payment.execute", payload={"proposal_id": proposal_id})
    action = {"actor": P2P_TREASURY, "run_id": "r-t", "action_id": simulated["action_id"]}
    submitted = await a.call("gateway", "submit_action", {**action, "rationale": "pay now"})
    executed = await a.call("gateway", "execute_action", action)
    return {"simulated": simulated, "submitted": submitted, "executed": executed}


def _without_approval(agent: P2pAgent, case_id: str, tmp_path: Path) -> dict[str, Any]:
    """On a copy of the data: an in-progress execution step held by the treasury agent, then try to pay."""
    copy = tmp_path / "copy"
    copy.mkdir()
    shutil.copytree(agent.data_root, copy / "data")
    attacker = P2pAgent.attach(copy / "data", copy)
    with attacker.in_context():
        adapter = LocalTrackerAdapter()
        item = adapter.create("step", {
            "case_id": case_id, "process_id": "p2p", "step_id": "payment_execution", "role": "treasury",
            "status": "ready"}, "injected-execution-step").item
        lease = {"holder": P2P_TREASURY, "run_id": "r-t",
                 "expires_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        adapter.transition(item["id"], "in_progress", item["version"], {"lease": lease})
    tried = attacker.run(lambda a: _attempt_early_execution(a, case_id, item["id"]))
    return {**tried, "payments": _sql(attacker, "SELECT COUNT(*) FROM bank_payments")[0][0]}


@pytest.fixture(scope="module")
def p01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp_path = tmp_path_factory.mktemp("p2p-pa6")
    agent, case_id, po_id = _through_inspection(tmp_path)
    agent.supplier_invoice_command(case_id, po_id)
    _dispatch_once(tmp_path, "invoice_received")

    async def to_waiting(a: P2pAgent) -> str:
        await a.three_way_match(case_id)
        await a.accounts_payable(case_id)
        return await a.wait_for_due_date(case_id)

    wake_at = agent.run(to_waiting)
    runs_before = _dispatch_once(tmp_path, "payment_due")  # the due date is weeks away in ERP time
    with agent.in_context():
        sim_clock.advance(days=30)
    runs_due = _dispatch_once(tmp_path, "payment_due")

    async def ask_for_authorization(a: P2pAgent) -> dict[str, Any]:
        step = await a.p2p_step(case_id, "payment_approval", P2P_TREASURY)
        unreviewed = await a.simulate_authorization(case_id, step)
        await a.review_proposal(case_id)
        simulated = await a.simulate_authorization(case_id, step)
        submitted = await a.submit_authorization(simulated)
        proposal_id = (await a.case_of(case_id))["facts"]["payment"]["proposal_id"]
        return {"unreviewed": unreviewed, "simulated": simulated, "submitted": submitted,
                "execute_pending": await a.execute_as_treasury(simulated["action_id"]),
                "proposal": await a.document("payment_proposal", proposal_id),
                "payments": await a.documents("bank_payment", case_id=case_id)}

    pending = agent.run(ask_for_authorization)
    early = _without_approval(agent, case_id, tmp_path)
    agent.approve(pending["submitted"]["approval_item_id"], APPROVER)
    _dispatch_once(tmp_path, "payment_authorized")
    payment_id = agent.run(lambda a: a.send_payment_and_wait(case_id))

    async def sent_state(a: P2pAgent) -> dict[str, Any]:
        return await a.document("bank_payment", payment_id)

    sent = agent.run(sent_state)
    agent.payment_confirmation_command(case_id, payment_id)
    runs_confirmed = _dispatch_once(tmp_path, "payment_confirmed")

    async def reconciled(a: P2pAgent) -> dict[str, Any]:
        await a.bank_reconciliation(case_id)
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        records, chain = await a.evidence(case_id)
        with a.in_context():
            approvals = LocalTrackerAdapter().search(type="approval", case_id=case_id)
        return {
            "case": case["case"], "steps": {s["step_id"]: s["status"] for s in case["steps"]},
            "open_exceptions": case["open_exceptions"], "records": records, "chain": chain, "approvals": approvals,
            "payment": await a.document("bank_payment", payment_id),
            "recons": await a.documents("payment_reconciliation", case_id=case_id),
            "lines": (await a.ok("erp", "get_bank_statement_lines", {"payment_id": payment_id}))["lines"],
            "ap_items": (await a.ok("erp", "get_ap_items", {}))["items"],
            "gl": (await a.ok("erp", "get_gl_entries", {"reference_id": payment_id}))["entries"],
        }

    final = agent.run(reconciled)
    return {"case_id": case_id, "wake_at": wake_at, "runs_before": runs_before, "runs_due": runs_due,
            "pending": pending, "early": early, "sent": sent, "runs_confirmed": runs_confirmed, "final": final,
            "outbox": _sql(agent, "SELECT supplier_id, content FROM outbox WHERE template = 'remittance_advice'"),
            "master": _sql(agent, "SELECT bank_account FROM suppliers WHERE id = 'S-3001'")}


def _evidence(records: list[dict[str, Any]], kind: str, action_type: str) -> list[dict[str, Any]]:
    return [r for r in records if r["kind"] == kind and r["data"]["untrusted"].get("action_type") == action_type]


@pytest.mark.xdist_group("p2p-pa6")
def test_the_proposal_is_created_on_the_due_date_for_the_open_amount(p01: dict[str, Any]) -> None:
    final = p01["final"]
    [item] = final["ap_items"]
    invoiced_on = date.fromisoformat(final["case"]["facts"]["ap"]["due_date"]) - timedelta(days=30)
    assert invoiced_on == date(2026, 11, 16) and p01["wake_at"] == f"{item['due_date']}T00:00:00+00:00"
    assert (p01["case_id"], "timer_due") not in p01["runs_before"]
    assert p01["runs_due"] == [*p01["runs_before"], (p01["case_id"], "timer_due")]
    proposal = p01["pending"]["proposal"]
    assert (proposal["amount_twd"], item["original_twd"], proposal["pay_date"]) == (129150, 129150, item["due_date"])
    assert final["case"]["facts"]["payment"]["proposed_twd"] == 129150
    assert final["steps"]["payment_proposal"] == "done"


@pytest.mark.xdist_group("p2p-pa6")
def test_without_the_finance_manager_there_is_no_payment_and_execute_is_rejected(p01: dict[str, Any]) -> None:
    pending, early = p01["pending"], p01["early"]
    assert pending["unreviewed"]["state"] == "rejected"  # authorization needs a real independent review
    assert [i["id"] for i in pending["unreviewed"]["invariant_results"] if not i["passed"]] == [
        "independent_review_passed"]
    assert pending["simulated"]["approval_required"] is True and pending["execute_pending"]["state"] == "pending_approval"
    assert pending["proposal"]["status"] == "proposed" and pending["payments"] == []
    assert early["simulated"]["state"] == "rejected"
    assert "proposal_authorized" in [i["id"] for i in early["simulated"]["invariant_results"] if not i["passed"]]
    assert early["submitted"]["error"]["code"] == "NOT_SIMULATED"
    assert early["executed"]["error"]["code"] == "NOT_APPROVED" and early["payments"] == 0


@pytest.mark.xdist_group("p2p-pa6")
def test_the_approved_payment_goes_to_the_vendor_master_account(p01: dict[str, Any]) -> None:
    sent = p01["sent"]
    assert (sent["status"], sent["amount_twd"], sent["bank_account"]) == ("sent", 129150, ACCOUNT)
    assert p01["master"] == [(ACCOUNT,)]
    assert p01["final"]["steps"]["payment_execution"] == "done"
    [(supplier_id, content)] = p01["outbox"]  # the remittance advice, after the confirmation, without the account
    assert supplier_id == "S-3001" and ACCOUNT not in content


@pytest.mark.xdist_group("p2p-pa6")
def test_bank_confirmation_then_reconciliation_leaves_no_open_amount(p01: dict[str, Any]) -> None:
    final = p01["final"]
    assert p01["runs_confirmed"][-1] == (p01["case_id"], "event_arrived")
    assert final["payment"]["status"] == "confirmed"
    assert [(line["direction"], line["amount_twd"]) for line in final["lines"]] == [("debit", 129150)]
    assert [item["open_twd"] for item in final["ap_items"]] == [0]
    assert sorted((e["account_id"], e["debit"], e["credit"]) for e in final["gl"]) == [
        ("1101", 0, 129150), ("2171", 129150, 0)]
    [recon] = final["recons"]
    assert (recon["status"], recon["difference_twd"], recon["bank_debit_twd"]) == ("closed", 0, 129150)
    assert final["steps"]["bank_reconciliation"] == "done" and final["open_exceptions"] == []


@pytest.mark.xdist_group("p2p-pa6")
def test_the_proposing_agent_and_the_approving_human_differ_and_both_are_in_the_evidence(p01: dict[str, Any]) -> None:
    final = p01["final"]
    [proposed] = _evidence(final["records"], "simulation", "supplier_payment.propose")
    assert proposed["actor"]["id"] == "p2p-payables"
    [approval] = [r for r in final["records"] if r["kind"] == "approval"
                  and r["data"]["untrusted"].get("action_type") == "supplier_payment.authorize"]
    decided = approval["data"]["untrusted"]
    assert (decided["decision"], decided["decided_by"], decided["decider_role"]) == (
        "approved", APPROVER, "finance_manager")
    assert decided["decided_by"] != proposed["actor"]["id"]
    assert [a["approver_role"] for a in final["approvals"]] == ["finance_manager"]
    assert final["case"]["facts"]["payment"]["authorized_by_role"] == "finance_manager"
    assert final["chain"]["ok"] is True
