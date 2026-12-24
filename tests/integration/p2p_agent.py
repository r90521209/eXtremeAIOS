"""Scripted, well-behaved P2P fake agent (XAIOS-180, Epic XAIOS-179, P-A).

Same plumbing as :class:`fake_agent.FakeAgent` (real MCP server subprocesses, temporary data directory, no fixed
ports); the P2P roster identities and the P2P human command ``aios.tools.p2p_demo`` instead of the O2C ones.
Later P-A stories add their steps to this class (PA-1: requisition and budget check).
"""

from __future__ import annotations

from typing import Any

from fake_agent import RUN_ID, FakeAgent, tool

P2P_BOSS, P2P_REQUISITION = "p2p-orchestrator", "p2p-requisition"
P01_TEXT = "生產課需要銅合金帶料 M-CU-01 300 kg，12/10 前到廠。"


class P2pAgent(FakeAgent):
    """P2P step protocol for the requisition role."""

    def requisition_command(self, text: str = P01_TEXT, requester: str = "E-2001") -> str:
        """The human command; returns the new case id (test setup of the P2P demo, not an agent action)."""
        done = tool(self.env, "p2p_demo", "requisition", "--data-dir", str(self.data_root),
                    "--requester", requester, "--text", text)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    async def p2p_step(self, case_id: str, step_id: str) -> dict[str, Any]:
        """The orchestrator opens the step; the requisition agent claims it."""
        opened = await self.write("tracker", "create_item", P2P_BOSS, type="step", case_id=case_id,
                                  fields={"step_id": step_id}, idempotency_key=f"{case_id}:{step_id}")
        return (await self.write("tracker", "claim_item", P2P_REQUISITION, item_id=opened["item"]["id"],
                                 lease_minutes=20))["item"]

    async def p2p_finish(self, case_id: str, step: dict[str, Any], facts: dict[str, Any], note: str) -> None:
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", P2P_REQUISITION, case_id=case_id, patch=facts,
                         expected_version=case["version"])
        current = await self.step_of(case_id, step["step_id"])
        await self.write("tracker", "transition_item", P2P_REQUISITION, item_id=step["id"], to_status="done",
                         expected_version=current["version"], note=note)

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str) -> dict[str, Any]:
        """decision, simulate, submit and (when approved by policy) execute; returns the three answers."""
        await self.write("evidence", "append_decision", P2P_REQUISITION, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write("gateway", "simulate_action", P2P_REQUISITION, case_id=case_id,
                                     step_item_id=step["id"], action_type=action_type, payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", P2P_REQUISITION, action_id=simulated["action_id"],
                                     rationale=rationale)
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action", {"actor": P2P_REQUISITION, "run_id": RUN_ID,
                                                                 "action_id": simulated["action_id"]})
        assert executed.get("state") == "verified", executed
        return {"simulated": simulated, "submitted": submitted, "executed": executed}

    async def requisition_and_budget(self, case_id: str) -> dict[str, Any]:
        """PA-1: the requisition becomes structured (P01 defaults) and its budget is committed."""
        requester = (await self.ok("erp", "get_requester", {"requester_id": "E-2001"}))["requester"]
        material = (await self.ok("erp", "get_material", {"material_id": "M-CU-01"}))["material"]
        cost_center = requester["cost_centers"][0]  # derived from the requester's master record
        budget_before = await self.ok("erp", "get_budget", {"cost_center": cost_center})
        step = await self.p2p_step(case_id, "requisition")
        payload = {"requester_id": requester["id"], "cost_center": cost_center, "needed_by": "2026-12-10",
                   "justification": "Production needs the copper alloy strip by 12/10.",
                   "lines": [{"material_id": material["id"], "qty": 300}]}
        created = await self.gateway_action(
            case_id, step, "purchase_requisition.create", payload,
            f"Map the request to {material['id']} x 300 {material['uom']} for {cost_center}, needed by 2026-12-10.")
        requisition_id = created["executed"]["erp_refs"]["document_id"]
        requisition = (await self.ok("erp", "get_document", {"doc_type": "purchase_requisition",
                                                              "doc_id": requisition_id}))["document"]
        estimate = float(created["simulated"]["derived"]["estimated_amount_twd"])
        await self.p2p_finish(case_id, step, {"requisition": {
            "id": requisition_id, "items": [{"material_id": material["id"], "qty": 300}], "needed_by": "2026-12-10",
            "cost_center": cost_center, "estimated_amount_twd": estimate}}, f"requisition {requisition_id} created")
        step = await self.p2p_step(case_id, "budget_check")
        committed = await self.gateway_action(
            case_id, step, "budget.commit", {"requisition_id": requisition_id},
            f"Commit the estimate of requisition {requisition_id} against {cost_center}.")
        budget_after = await self.ok("erp", "get_budget", {"cost_center": cost_center})
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        await self.p2p_finish(case_id, step, {"budget": {
            "commitment_id": committed["executed"]["erp_refs"]["document_id"],
            "remaining_twd": float(budget_after["remaining_twd"]), "within_budget": True,
            "within_requester_limit": True}}, "budget committed")
        records, _ = await self.evidence(case_id)
        return {"requisition": requisition, "created": created, "committed": committed, "records": records,
                "budget_before": budget_before, "budget_after": budget_after, "open_approvals": case["open_approvals"]}
