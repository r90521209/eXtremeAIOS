"""PA-10 (XAIOS-192, Epic XAIOS-179): a payment block set after the proposal stops authorization and execution (D52).

One test per acceptance criterion (D45), both reading the one P01 run of the module-scoped fixture. Finance acting in
the ERP is simulated by setting the block directly in the temporary ERP database (test setup only; the product has no
command that sets a block). Temporary data directories, no fixed ports.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import sim_clock
from aios.adapters.tracker.local import LocalTrackerAdapter
from p2p_agent import P2P_TREASURY, P2pAgent
from p2p_flows import TENANT, sql
from test_p2p_invoice_match_ap import _through_inspection
from test_p2p_receipt_inspection import _dispatch_once

APPROVER = "human:fin.mgr"


def _set(agent: P2pAgent, statement: str, *args: Any) -> None:
    """Test setup: finance changes the ERP directly (the connection is read-write on the temporary database)."""
    with closing(sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")) as connection, connection:
        connection.execute(statement, args)


def _failed(simulated: dict[str, Any]) -> list[str]:
    return [i["id"] for i in simulated["invariant_results"] if not i["passed"]]


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp_path: Path = tmp_path_factory.mktemp("p2p-pa10")
    agent, case_id, po_id = _through_inspection(tmp_path)
    agent.supplier_invoice_command(case_id, po_id)
    _dispatch_once(tmp_path, "invoice_received")

    async def to_waiting(a: P2pAgent) -> None:
        await a.three_way_match(case_id)
        await a.accounts_payable(case_id)
        await a.wait_for_due_date(case_id)

    agent.run(to_waiting)
    with agent.in_context():
        sim_clock.advance(days=30)
    _dispatch_once(tmp_path, "payment_due")

    # Criterion 1: the supplier is blocked after the proposal; the authorization is rejected, no approval item.
    _set(agent, "UPDATE suppliers SET payment_block = 1 WHERE id = 'S-3001'")

    async def authorize(a: P2pAgent) -> dict[str, Any]:
        step = await a.p2p_step(case_id, "payment_approval", P2P_TREASURY)
        await a.review_proposal(case_id)
        blocked = await a.simulate_authorization(case_id, step)
        with a.in_context():
            approvals = LocalTrackerAdapter().search(type="approval", case_id=case_id)
        # Finance lifts the block; the authorization goes through.
        _set(agent, "UPDATE suppliers SET payment_block = 0 WHERE id = 'S-3001'")
        simulated = await a.simulate_authorization(case_id, step)
        return {"blocked": blocked, "approvals": approvals, "submitted": await a.submit_authorization(simulated)}

    first = agent.run(authorize)
    supplier_blocked, approvals, submitted = first["blocked"], first["approvals"], first["submitted"]
    agent.approve(submitted["approval_item_id"], APPROVER)
    _dispatch_once(tmp_path, "payment_authorized")

    # Criterion 2: the invoice is blocked after the authorization; the execution is rejected, no bank payment.
    invoice_id = agent.run(lambda a: a.case_of(case_id))["facts"]["invoice"]["id"]
    _set(agent, "UPDATE supplier_invoices SET payment_block = 'match_pending' WHERE id = ?", invoice_id)

    async def blocked_execution(a: P2pAgent) -> dict[str, Any]:
        proposal_id = (await a.case_of(case_id))["facts"]["payment"]["proposal_id"]
        step = await a.p2p_step(case_id, "payment_execution", P2P_TREASURY)
        simulated = await a.write("gateway", "simulate_action", P2P_TREASURY, case_id=case_id, step_item_id=step["id"],
                                  action_type="supplier_payment.execute", payload={"proposal_id": proposal_id})
        executed = await a.call("gateway", "execute_action", {
            "actor": P2P_TREASURY, "run_id": "r-t", "action_id": simulated["action_id"]})
        return {"simulated": simulated, "executed": executed}

    invoice_blocked = agent.run(blocked_execution)
    return {"supplier_blocked": supplier_blocked, "approvals": approvals, "invoice_blocked": invoice_blocked,
            "payments": sql(agent, "SELECT COUNT(*) FROM bank_payments")[0][0]}


@pytest.mark.xdist_group("p2p-pa10")
def test_a_supplier_block_after_the_proposal_rejects_the_authorization_and_creates_no_approval(
    run: dict[str, Any],
) -> None:
    simulated = run["supplier_blocked"]
    assert simulated["state"] == "rejected" and _failed(simulated) == ["no_payment_block"]
    assert run["approvals"] == []


@pytest.mark.xdist_group("p2p-pa10")
def test_an_invoice_block_after_the_authorization_rejects_the_execution_and_sends_no_payment(
    run: dict[str, Any],
) -> None:
    blocked = run["invoice_blocked"]
    assert blocked["simulated"]["state"] == "rejected" and _failed(blocked["simulated"]) == ["no_payment_block"]
    assert blocked["executed"]["error"]["code"] == "NOT_APPROVED" and run["payments"] == 0
