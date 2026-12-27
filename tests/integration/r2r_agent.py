"""Scripted, well-behaved R2R fake agent (XAIOS-203, Epic XAIOS-202, R-A).

Same plumbing as :class:`fake_agent.FakeAgent` (real MCP server subprocesses, temporary data directory, no fixed
ports); the R2R roster identities and the R2R human command ``aios.tools.r2r_demo`` instead of the O2C ones. Later R-A
stories add their steps to this class (RA-1: source transactions and data collection; RA-2, XAIOS-204: journal
preparation, accounting rule validation, subledger close and posting with its independent review).
"""

from __future__ import annotations

from typing import Any

from fake_agent import RUN_ID, FakeAgent, tool

R2R_BOSS, R2R_CLOSE = "r2r-orchestrator", "r2r-close"
R2R_JOURNALS, R2R_LEDGER = "r2r-journals", "r2r-ledger"
VERIFIER = "assurance-verifier"
PERIOD, ENTITY = "2026-10", "E-TW01"
SUBLEDGERS = ("receivables", "payables", "inventory", "fixed_assets")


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

    async def journals(self, **filters: Any) -> list[dict[str, Any]]:
        return (await self.ok("erp", "search_journals", {"period": PERIOD, **filters}))["journals"]

    async def journal_preparation(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-2, step 3: one parked journal per recurring template due; the agent names the basis, never an amount."""
        step = await self.r2r_step(case_id, "journal_preparation", R2R_JOURNALS)
        templates = (await self.ok("erp", "get_journal_templates", {"period": PERIOD, "entity_id": ENTITY}))["templates"]
        parked: dict[str, dict[str, Any]] = {}
        for template in templates:
            basis = await self.ok("erp", "get_calculation_basis", {
                "basis_type": template["basis_type"], "period": PERIOD, "entity_id": ENTITY})
            assert await self.journals(entity_id=ENTITY, template_id=template["id"]) == []
            parked[template["id"]] = await self.gateway_action(
                case_id, step, "journal.park",
                {"close_run_id": run_id, "entity_id": ENTITY, "template_id": template["id"],
                 "basis_document_id": basis["basis_document_id"], "manual_lines": None, "supporting_document_id": None},
                f"Park the {template['id']} journal from {basis['basis_document_id']}.", R2R_JOURNALS)
        manual = sum(1 for done in parked.values() if done["simulated"]["derived"]["is_manual"])
        await self.r2r_finish(case_id, step, {"journals": {
            "parked_count": len(parked), "parked_batch_id": run_id, "manual_count": manual}},
            f"{len(parked)} recurring journals parked", R2R_JOURNALS)
        return {"parked": parked, "journals": await self.journals()}

    async def accounting_rule_validation(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-2, step 4: the preparer is another identity; the whole batch is validated."""
        step = await self.r2r_step(case_id, "accounting_rule_validation", R2R_LEDGER)
        done = await self.gateway_action(case_id, step, "journal_batch.validate", {"close_run_id": run_id},
                                         "Apply the tenant rule set to every parked journal.", R2R_LEDGER)
        report_id = done["executed"]["erp_refs"]["document_id"]
        derived = done["simulated"]["derived"]
        await self.r2r_finish(case_id, step, {"validation": {
            "report_id": report_id, "error_count": derived["error_count"], "warning_count": derived["warning_count"]}},
            f"validation report {report_id}", R2R_LEDGER)
        return {"validated": done, "report_id": report_id}

    async def subledger_processing(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-2, step 5: close each tenant subledger of the entity."""
        step = await self.r2r_step(case_id, "subledger_processing", R2R_LEDGER)
        closed: dict[str, dict[str, Any]] = {}
        summaries: dict[str, dict[str, Any]] = {}
        for name in SUBLEDGERS:
            query = {"subledger": name, "period": PERIOD, "entity_id": ENTITY}
            await self.ok("erp", "get_subledger_summary", query)
            closed[name] = await self.gateway_action(
                case_id, step, "subledger.close",
                {"close_run_id": run_id, "entity_id": ENTITY, "subledger": name},
                f"Close the {name} subledger of {ENTITY} for {PERIOD}.", R2R_LEDGER)
            summaries[name] = await self.ok("erp", "get_subledger_summary", query)
        await self.r2r_finish(case_id, step, {"subledgers": {
            "closed": [f"{ENTITY}/{name}" for name in closed],
            "control_difference_twd": sum(float(c["simulated"]["derived"]["control_account_difference_twd"])
                                          for c in closed.values())}}, "subledgers closed", R2R_LEDGER)
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        return {"closed": closed, "summaries": summaries, "open_approvals": case["open_approvals"]}

    async def gl_posting(self, case_id: str, run_id: str, report_id: str) -> dict[str, Any]:
        """RA-2, step 6: post the validated batch; the verifier's independent review completes the step's evidence."""
        query = {"period": PERIOD, "entity_id": ENTITY}
        before = await self.ok("erp", "get_trial_balance", query)
        step = await self.r2r_step(case_id, "gl_posting", R2R_LEDGER)
        posted = await self.gateway_action(
            case_id, step, "journal_batch.post", {"close_run_id": run_id, "validation_report_id": report_id},
            f"Post the batch validated in {report_id}; the subledgers are closed.", R2R_LEDGER)
        after = await self.ok("erp", "get_trial_balance", query)
        journals = await self.journals()
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="gl_posting", verdict="pass",
                         findings=[f"{j['id']}: {j['status']}, {j['amount_twd']}" for j in journals])
        await self.r2r_finish(case_id, step, {"posting": {
            "batch_id": posted["executed"]["erp_refs"]["document_id"],
            "posted_count": sum(1 for j in journals if j["status"] == "posted"),
            "trial_balance_balanced": after["balanced"]}}, "batch posted", R2R_LEDGER)
        return {"posted": posted, "before": before, "after": after, "journals_after": journals,
                "step": await self.step_of(case_id, "gl_posting"),
                "evidence": await self.ok("evidence", "check_step_completeness",
                                          {"case_id": case_id, "step_id": "gl_posting"})}
