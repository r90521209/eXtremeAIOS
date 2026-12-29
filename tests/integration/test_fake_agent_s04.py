"""Fake agent, scenario S04 (XAIOS-157, D2-7a): overdue customer over the limit, credit manager approves, then ship.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path

from d2_flows import S04_ADDRESS, run_s04

ADDRESS = S04_ADDRESS


def test_s04_waits_for_credit_manager_then_ships(tmp_path: Path) -> None:
    out = run_s04(tmp_path)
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
