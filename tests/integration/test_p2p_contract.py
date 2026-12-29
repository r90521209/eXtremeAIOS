"""XAIOS-249: the purchase contract of a large order (scenario P02).

One test per acceptance criterion (D45), through real MCP server subprocesses, temporary data directories and no fixed
ports. AC1 runs ``p2p_flows.run_p02``; AC2 asks for contracts that differ from the order or come too early.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from p2p_agent import P2P_SOURCING, P2pAgent
from p2p_flows import P2P_STEPS, run_p02, sql
from test_p2p_receipt_inspection import PRICES


@pytest.mark.xdist_group("p2p-contract-p02")
def test_ac1_p02_large_order_runs_to_closed_with_contract(tmp_path: Path) -> None:
    out = run_p02(tmp_path)
    assert out["closed"]["status"] == "closed"
    assert out["steps"]["contract"]["status"] == "done"
    [contract] = out["contracts"]
    assert (contract["po_id"], contract["status"]) == (out["po_id"], "signed")
    assert contract["signed_at"]
    assert out["facts"]["contract"] == {"id": contract["id"], "signed_at": contract["signed_at"]}
    assert [e["type"] for e in out["events"]] == ["supplier.contract_signed"]
    approved = ["budget.commit", "purchase_order.issue", "purchase_contract.finalize", "supplier_payment.authorize"]
    assert [h.removeprefix("approve:") for h in out["human"] if h.startswith("approve:")] == approved
    assert len(out["approvals"]) == 4
    decided = [r["data"]["untrusted"] for r in out["records"] if r["kind"] == "approval"]
    assert [a["action_type"] for a in decided if "decided_by" in a] == approved
    gaps = {sid: sorted({m["rule"] for m in r["missing"]}) for sid, r in out["complete"].items()}
    assert gaps == {sid: [] for sid in P2P_STEPS}
    assert out["chain"]["ok"] is True


@pytest.mark.xdist_group("p2p-contract-reject")
def test_ac2_contract_with_other_terms_or_unconfirmed_order_is_rejected(tmp_path: Path) -> None:
    agent = P2pAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.requisition_command()

    async def sourcing(a: P2pAgent) -> None:
        await a.requisition_and_budget(case_id)
        await a.supplier_selection(case_id)
        await a.rfq_and_wait(case_id)

    agent.run(sourcing)
    for supplier_id, price in PRICES.items():
        agent.supplier_quote_command(case_id, supplier_id, price)

    async def finalize(a: P2pAgent, step: dict[str, Any], po_id: str, price_change: int) -> dict[str, Any]:
        order = await a.document("purchase_order", po_id)
        lines = [{**line, "unit_price": line["unit_price"] + price_change} for line in order["lines"]]
        return await a.write("gateway", "simulate_action", P2P_SOURCING, case_id=case_id, step_item_id=step["id"],
                             action_type="purchase_contract.finalize",
                             payload={"po_id": po_id,
                                      "terms": {"payment_terms": order["payment_terms"], "lines": lines}})

    async def too_early(a: P2pAgent) -> tuple[str, dict[str, Any], dict[str, Any]]:
        await a.compare_and_award(case_id)
        po_id = (await a.purchase_order_and_wait(case_id))["po_id"]
        assert (await a.document("purchase_order", po_id))["status"] == "issued"
        # The tracker opens the contract step only after the order step is done: the agent finishes that step without
        # the supplier's confirmation, which is what the po_confirmed invariant has to stop.
        ordered = await a.resume(case_id, "purchase_order", P2P_SOURCING, "not waiting for the confirmation")
        await a.p2p_move(case_id, ordered, "done", "finished too early", P2P_SOURCING)
        step = await a.p2p_step(case_id, "contract", P2P_SOURCING)
        return po_id, step, await finalize(a, step, po_id, 0)

    po_id, step, early = agent.run(too_early)
    agent.po_confirmation_command(case_id, po_id)
    other = agent.run(lambda a: finalize(a, step, po_id, 1))

    def passed(result: dict[str, Any]) -> dict[str, bool]:
        return {r["id"]: r["passed"] for r in result["invariant_results"]}

    assert early["state"] == "rejected"
    assert passed(early) == {"po_confirmed": False, "terms_match_po": True}
    assert other["state"] == "rejected"
    assert passed(other) == {"po_confirmed": True, "terms_match_po": False}
    assert other["derived"]["deviates_from_po"] is True
    assert sql(agent, "SELECT COUNT(*) FROM purchase_contracts") == [(0,)]
