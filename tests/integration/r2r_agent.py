"""Scripted, well-behaved R2R fake agent (XAIOS-203, Epic XAIOS-202, R-A).

Same plumbing as :class:`fake_agent.FakeAgent` (real MCP server subprocesses, temporary data directory, no fixed
ports); the R2R roster identities and the R2R human command ``aios.tools.r2r_demo`` instead of the O2C ones. Later R-A
stories add their steps to this class (RA-1: source transactions and data collection).
"""

from __future__ import annotations

from typing import Any

from fake_agent import RUN_ID, FakeAgent, tool

R2R_BOSS, R2R_CLOSE = "r2r-orchestrator", "r2r-close"
PERIOD, ENTITY = "2026-10", "E-TW01"


class R2rAgent(FakeAgent):
    """R2R step protocol for the close-management role."""

    def seed_period(self, period: str = PERIOD) -> str:
        """The demo command that loads the fixed dataset of the period (test setup, not an agent action)."""
        done = tool(self.env, "demo", "--data-dir", str(self.data_root), "seed-period", "--period", period)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def open_close_command(self, period: str = PERIOD, entity: str = ENTITY) -> str:
        """The human command; returns the new case id (test setup of the R2R demo, not an agent action)."""
        done = tool(self.env, "r2r_demo", "open-close", "--data-dir", str(self.data_root),
                    "--period", period, "--entity", entity)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    async def r2r_step(self, case_id: str, step_id: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """The orchestrator opens the step; the role agent claims it."""
        opened = await self.write("tracker", "create_item", R2R_BOSS, type="step", case_id=case_id,
                                  fields={"step_id": step_id}, idempotency_key=f"{case_id}:{step_id}")
        return (await self.write("tracker", "claim_item", actor, item_id=opened["item"]["id"], lease_minutes=20))["item"]

    async def r2r_finish(self, case_id: str, step: dict[str, Any], facts: dict[str, Any], note: str,
                         actor: str = R2R_CLOSE) -> None:
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", actor, case_id=case_id, patch=facts,
                         expected_version=case["version"])
        current = await self.step_of(case_id, step["step_id"])
        await self.write("tracker", "transition_item", actor, item_id=step["id"], to_status="done",
                         expected_version=current["version"], note=note)

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """decision, simulate, submit and (when approved by policy) execute; returns the three answers."""
        await self.write("evidence", "append_decision", actor, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write("gateway", "simulate_action", actor, case_id=case_id,
                                     step_item_id=step["id"], action_type=action_type, payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", actor, action_id=simulated["action_id"],
                                     rationale=rationale)
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action", {"actor": actor, "run_id": RUN_ID,
                                                                 "action_id": simulated["action_id"]})
        assert executed.get("state") == "verified", executed
        return {"simulated": simulated, "submitted": submitted, "executed": executed}

    async def source_transactions(self, case_id: str) -> dict[str, Any]:
        """RA-1, step 1: start the close run; the period of the entity becomes closing."""
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        period, entities = case["facts"]["close"]["period"], case["facts"]["close"]["entities"]
        before = (await self.ok("erp", "get_period", {"period": period, "entity_id": entities[0]}))["periods"]
        step = await self.r2r_step(case_id, "source_transactions")
        initiated = await self.gateway_action(
            case_id, step, "close.initiate", {"period": period, "entities": entities},
            f"Start the close run of {period} for {', '.join(entities)}: the preceding period is locked.")
        run_id = initiated["executed"]["erp_refs"]["document_id"]
        derived = initiated["simulated"]["derived"]
        after = (await self.ok("erp", "get_period", {"period": period, "entity_id": entities[0]}))["periods"]
        await self.r2r_finish(case_id, step, {"cutoff": {
            "close_run_id": run_id, "unposted_documents": derived["unposted_subledger_documents"],
            "open_operational_cases": derived["open_operational_cases"]}}, f"close run {run_id} started")
        return {"initiated": initiated, "run_id": run_id, "period_before": before, "period_after": after}

    async def data_collection(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-1, step 2: every item is present, so the step does not wait; the data is certified."""
        checklist = await self.ok("erp", "get_close_checklist", {"close_run_id": run_id})
        step = await self.r2r_step(case_id, "data_collection")
        certified = await self.gateway_action(
            case_id, step, "close_data.certify", {"close_run_id": run_id},
            "The checklist items the ERP holds are all present; certify the data of the close run.")
        certificate_id = certified["executed"]["erp_refs"]["document_id"]
        certificate = (await self.ok("erp", "get_document", {"doc_type": "data_certificate",
                                                              "doc_id": certificate_id}))["document"]
        derived = certified["simulated"]["derived"]
        await self.r2r_finish(case_id, step, {"data": {
            "certificate_id": certificate_id, "completeness_pct": float(derived["completeness_pct"]),
            "missing_items": derived["missing_items"]}}, f"data certificate {certificate_id}")
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        return {"checklist": checklist, "certified": certified, "certificate": certificate,
                "open_approvals": case["open_approvals"]}
