"""Fake agent, scenario S04 (XAIOS-157, D2-7a): overdue customer over the limit, credit manager approves, then ship.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import PRODUCT, FakeAgent

QTY, PRICE = 10000, 10.5  # 105,000 TWD, below the contract skip threshold
ADDRESS = "新北市板橋區文化路200號"  # C-1002 registered_address in the seed


def test_s04_waits_for_credit_manager_then_ships(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1002", QTY, "net30")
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
    assert out["approval"]["approver_role"] == "credit_manager"
    assert out["early"]["state"] == "pending_approval" and out["early"]["erp_refs"] == {}
    assert out["order_early"]["credit_status"] == "credit_hold"
    assert out["order"]["credit_status"] == "released"
    steps = out["steps"]
    assert steps["contract"]["outcome"] == "skipped"
    assert steps["credit_check"]["status"] == "done" and steps["availability"]["status"] == "done"
    assert steps["fulfillment"]["status"] == "cancelled" and steps["fulfillment"]["outcome"] == "skipped"
    assert out["shipped"]["executed"]["state"] == "verified"
    assert out["address"] == ADDRESS
    assert [(s["status"], s["ship_to"]) for s in out["shipments"]] == [("released", ADDRESS)]
    assert out["chain"]["ok"] is True
    # R5 (tool_call records) and R6 (independent review) come from the runtime hooks and the reviewer, which the
    # scripted agent does not have; every other completeness rule must hold for the completed steps (the shipment step stays open until delivery).
    gaps = {sid: sorted({m["rule"] for m in r["missing"]} - {"R5", "R6"}) for sid, r in out["complete"].items()}
    assert gaps == {sid: [] for sid in out["complete"]}, out["complete"]
