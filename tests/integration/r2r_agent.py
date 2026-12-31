"""Scripted, well-behaved R2R fake agent (XAIOS-203, Epic XAIOS-202, R-A).

Same plumbing as :class:`fake_agent.FakeAgent` (real MCP server subprocesses, temporary data directory, no fixed
ports); the R2R roster identities and the R2R human command ``aios.tools.r2r_demo`` instead of the O2C ones. Later R-A
stories add their steps to this class (RA-1: source transactions and data collection; RA-2, XAIOS-204: journal
preparation, accounting rule validation, subledger close and posting with its independent review; RA-3, XAIOS-205:
account reconciliation and the accrual with its human approval and independent review; RA-4a-2, XAIOS-228: the
financial statements with their independent review; RA-4b, XAIOS-222: the disclosure package with its human
approval; RA-5, XAIOS-207: the sign-off by the controller; RA-5a-2, XAIOS-253: the audit evidence package; RA-5b,
XAIOS-223: publication on the CFO's authority and the period lock).
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from fake_agent import RUN_ID, TENANT, FakeAgent, tool

R2R_BOSS, R2R_CLOSE = "r2r-orchestrator", "r2r-close"
R2R_JOURNALS, R2R_LEDGER = "r2r-journals", "r2r-ledger"
R2R_RECONCILIATION, R2R_REPORTING = "r2r-reconciliation", "r2r-reporting"
R2R_SIGNOFF = "r2r-signoff"
VERIFIER = "assurance-verifier"
CONTROLLER = "human:controller"
PERIOD, ENTITY = "2026-10", "E-TW01"
NEXT_PERIOD = "2026-11"
SUBLEDGERS = ("receivables", "payables", "inventory", "fixed_assets")
RECONCILIATION_ACCOUNTS = ("1101", "1191", "1210", "1600", "2171", "2179", "2130")  # the tenant reconciliation list
DISCLOSURE_SCHEDULES = ("receivables_aging", "payables_aging", "fixed_asset_movement",  # the tenant checklist
                        "related_party_balances_and_transactions", "revenue_by_product")


def disclosure_sections(version_id: str, schedules: tuple[str, ...] = DISCLOSURE_SCHEDULES) -> list[dict[str, str]]:
    """Narrative notes whose figures are only references: two statement lines and one total per included schedule."""
    def ref(key: str) -> str:
        return f"{{{{ref:{version_id}:{key}}}}}"

    notes = {
        "receivables_aging": ("應收帳款", "receivables_aging.total"),
        "payables_aging": ("應付帳款", "payables_aging.total"),
        "fixed_asset_movement": ("固定資產期末成本", "fixed_asset_movement.cost_ending"),
        "related_party_balances_and_transactions": (
            "關係人應收款", "related_party_balances_and_transactions.receivable_ending"),
        "revenue_by_product": ("營收（無產品維度）", "revenue_by_product.total"),
    }
    sections = [{"title": "營收與固定資產", "text": (
        f"營收為 {ref('income_statement.revenue')}，固定資產淨額為 {ref('balance_sheet.fixed_assets_net')}。")}]
    sections += [{"title": title, "text": f"{title}為 {ref(f'schedules.{key}')}。"}
                 for name, (title, key) in notes.items() if name in schedules]
    return sections


class R2rAgent(FakeAgent):
    """R2R step protocol for the close-management role."""

    # ``check_step_completeness`` ingests the spool before it reads. A test of a gateway that must ingest itself
    # (XAIOS-253) switches the step methods' own checks off; their ``evidence`` answer is then ``None``.
    read_evidence = True

    async def evidence_of(self, case_id: str, step_id: str) -> dict[str, Any] | None:
        if not self.read_evidence:
            return None
        return await self.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": step_id})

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

    async def gateway_submit(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """decision, simulate and submit; the two answers. The request may be approved by policy or wait."""
        await self.write("evidence", "append_decision", actor, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write("gateway", "simulate_action", actor, case_id=case_id,
                                     step_item_id=step["id"], action_type=action_type, payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", actor, action_id=simulated["action_id"],
                                     rationale=rationale)
        return {"simulated": simulated, "submitted": submitted}

    async def execute_as(self, actor: str, action_id: str) -> dict[str, Any]:
        """Raw answer: a refusal such as NOT_APPROVED is data the caller looks at."""
        return await self.call("gateway", "execute_action", {"actor": actor, "run_id": RUN_ID, "action_id": action_id})

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """decision, simulate, submit and (when approved by policy) execute; returns the three answers."""
        done = await self.gateway_submit(case_id, step, action_type, payload, rationale, actor)
        assert done["submitted"]["state"] == "approved", done["submitted"]
        executed = await self.execute_as(actor, done["simulated"]["action_id"])
        assert executed.get("state") == "verified", executed
        return {**done, "executed": executed}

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
                "evidence": await self.evidence_of(case_id, "gl_posting")}

    async def account_reconciliation(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-3, step 7: every listed account, explained by its open items; the gateway reads every balance."""
        step = await self.r2r_step(case_id, "account_reconciliation", R2R_RECONCILIATION)
        certified: dict[str, dict[str, Any]] = {}
        balances: dict[str, dict[str, Any]] = {}
        certificates: dict[str, dict[str, Any]] = {}
        for account_id in RECONCILIATION_ACCOUNTS:
            balances[account_id] = await self.ok("erp", "get_account_balance", {
                "account_id": account_id, "period": PERIOD, "entity_id": ENTITY})
            certified[account_id] = await self.gateway_action(
                case_id, step, "account_reconciliation.certify",
                {"close_run_id": run_id, "entity_id": ENTITY, "account_id": account_id,
                 "reconciling_item_ids": [item["id"] for item in balances[account_id]["open_items"]]},
                f"Reconcile account {account_id} of {ENTITY} for {PERIOD} to its supporting source.",
                R2R_RECONCILIATION)
            document_id = certified[account_id]["executed"]["erp_refs"]["document_id"]
            certificates[account_id] = (await self.ok("erp", "get_document", {
                "doc_type": "reconciliation_certificate", "doc_id": document_id}))["document"]
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        await self.r2r_finish(case_id, step, {"recon": {
            "accounts_total": len(RECONCILIATION_ACCOUNTS), "accounts_certified": len(certificates),
            "unexplained_difference_twd": sum(abs(c["unexplained_difference_twd"]) for c in certificates.values())}},
            f"{len(certificates)} accounts reconciled", R2R_RECONCILIATION)
        return {"certified": certified, "balances": balances, "certificates": certificates,
                "open_approvals": case["open_approvals"]}

    async def accrual_state(self) -> dict[str, Any]:
        """What the ERP holds of the accrual: the journals of this and the next period and the ledger of the period."""
        return {"journals": await self.journals(),
                "next_journals": (await self.ok("erp", "search_journals", {"period": NEXT_PERIOD}))["journals"],
                "entries": (await self.ok("erp", "get_gl_entries", {"period": PERIOD}))["entries"],
                "trial_balance": await self.ok("erp", "get_trial_balance", {"period": PERIOD, "entity_id": ENTITY})}

    async def accruals_adjustments(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-3, step 8: the GRNI accrual waits for the controller, then executes; the verifier reviews the step.

        ``early`` is the answer to an execute before the approval, ``pending`` what the ERP held at that moment.
        """
        step = await self.r2r_step(case_id, "accruals_adjustments", R2R_JOURNALS)
        basis = await self.ok("erp", "get_calculation_basis", {
            "basis_type": "goods_received_not_invoiced", "period": PERIOD, "entity_id": ENTITY})
        basis_id = basis["basis_document_id"]
        rationale = f"Accrue the goods received but not invoiced in {PERIOD}, from {basis_id}."
        before = await self.accrual_state()
        done = await self.gateway_submit(
            case_id, step, "adjusting_journal.post",
            {"close_run_id": run_id, "entity_id": ENTITY, "adjustment_type": "goods_received_not_invoiced",
             "basis_document_id": basis_id, "reconciliation_certificate_id": None, "rationale": rationale},
            rationale, R2R_JOURNALS)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        action_id = done["simulated"]["action_id"]
        early = await self.execute_as(R2R_JOURNALS, action_id)
        pending = await self.accrual_state()
        approval = await self.approval_of(case_id)
        self.approve(approval["id"], CONTROLLER)
        await self.ok("gateway", "get_action", {"action_id": action_id})
        current = await self.step_of(case_id, "accruals_adjustments")
        await self.write("tracker", "transition_item", R2R_JOURNALS, item_id=step["id"], to_status="in_progress",
                         expected_version=current["version"], note="approval granted, resuming")
        await self.write("tracker", "claim_item", R2R_JOURNALS, item_id=step["id"], lease_minutes=20)
        executed = await self.execute_as(R2R_JOURNALS, action_id)
        assert executed.get("state") == "verified", executed
        after = await self.accrual_state()
        journal_id = executed["erp_refs"]["document_id"]
        finding = f"{journal_id}: accrual from {basis_id}, {done['simulated']['derived']['amount_twd']}"
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="accruals_adjustments",
                         verdict="pass", findings=[finding])
        await self.r2r_finish(case_id, step, {"adjustments": {
            "posted_count": 1, "total_twd": float(done["simulated"]["derived"]["amount_twd"]),
            "types": ["goods_received_not_invoiced"]}}, f"accrual {journal_id}", R2R_JOURNALS)
        return {**done, "basis": basis, "before": before, "early": early, "pending": pending, "approval": approval,
                "executed": executed, "after": after, "step": await self.step_of(case_id, "accruals_adjustments")}

    async def simulate_statements(
        self, case_id: str, step: dict[str, Any], run_id: str, comparison_period: str | None = None,
        variance_explanations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """RA-4a-2: one simulation of the statements, without submitting it."""
        return await self.write(
            "gateway", "simulate_action", R2R_REPORTING, case_id=case_id, step_item_id=step["id"],
            action_type="financial_statements.generate",
            payload={"close_run_id": run_id, "comparison_period": comparison_period,
                     "variance_explanations": variance_explanations})

    async def financial_statements(self, case_id: str, run_id: str, before_finish: Any = None) -> dict[str, Any]:
        """RA-4a-2, step 11: generate without a comparison (demo policy), then the verifier checks the version against
        the trial balance. ``before_finish(step)`` runs while the step is still claimed."""
        step = await self.r2r_step(case_id, "financial_statements", R2R_REPORTING)
        done = await self.gateway_action(
            case_id, step, "financial_statements.generate",
            {"close_run_id": run_id, "comparison_period": None, "variance_explanations": None},
            "Generate the statements from the ledger; the tenant policy compares no period.", R2R_REPORTING)
        version_id = done["executed"]["erp_refs"]["document_id"]
        version = await self.ok("erp", "get_financial_statements", {"version_id": version_id})
        balance = await self.ok("erp", "get_trial_balance", {"period": PERIOD, "entity_id": ENTITY})
        probed = None if before_finish is None else await before_finish(step)
        # Independent check: the asset accounts of the trial balance (1xxx) against the version's total.
        assets = round(sum(line["balance"] for line in balance["lines"] if line["account_id"].startswith("1")), 2)
        sheet = {line["line"]: line["value"] for line in version["statements"]["balance_sheet"]}
        passed = balance["balanced"] and assets == sheet["total_assets"] == sheet["total_liabilities_and_equity"]
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="financial_statements",
                         verdict="pass" if passed else "fail",
                         findings=[f"{version_id}: total assets {sheet['total_assets']}, trial balance {assets}"])
        material = done["simulated"]["derived"]["material_variance_count"]
        await self.r2r_finish(case_id, step, {"statements": {
            "version_id": version_id, "material_variances": material,
            "tie_out_passed": all(tie["passed"] for tie in version["tie_outs"])}},
            f"statements version {version_id}", R2R_REPORTING)
        return {**done, "version": version, "trial_balance": balance, "probed": probed,
                "step": await self.step_of(case_id, "financial_statements"),
                "evidence": await self.evidence_of(case_id, "financial_statements")}

    async def data_collection_without_action(self, case_id: str) -> None:
        """Step 2 completed with its facts and a decision only, no action (the tracker allows it until XAIOS-252)."""
        step = await self.r2r_step(case_id, "data_collection")
        await self.write("evidence", "append_decision", R2R_CLOSE, case_id=case_id, step_id="data_collection",
                         summary="The data of the period is taken as complete.")
        await self.r2r_finish(case_id, step, {"data": {
            "certificate_id": "none", "completeness_pct": 100, "missing_items": []}}, "data collected")

    async def close_through_statements(self, case_id: str, *, certify_data: bool = True) -> tuple[str, str]:
        """Steps 1 to 11 along the normal path (9 and 10 skipped); the close run id and the statements version id."""
        run_id = (await self.source_transactions(case_id))["run_id"]
        if certify_data:
            await self.data_collection(case_id, run_id)
        else:
            await self.data_collection_without_action(case_id)
        await self.journal_preparation(case_id, run_id)
        validated = await self.accounting_rule_validation(case_id, run_id)
        await self.subledger_processing(case_id, run_id)
        await self.gl_posting(case_id, run_id, validated["report_id"])
        await self.account_reconciliation(case_id, run_id)
        await self.accruals_adjustments(case_id, run_id)
        for skipped in ("intercompany_reconciliation", "consolidation"):
            answer = await self.skip_when_single_entity(case_id, await self.open_r2r_step(case_id, skipped))
            assert "error" not in answer, answer
        statements = await self.financial_statements(case_id, run_id)
        return run_id, statements["version"]["statements"]["version_id"]

    async def simulate_disclosure(
        self, case_id: str, step: dict[str, Any], version_id: str, sections: list[dict[str, str]],
        schedules: tuple[str, ...] = DISCLOSURE_SCHEDULES,
    ) -> dict[str, Any]:
        """RA-4b: one simulation of the disclosure package, without submitting it."""
        return await self.write(
            "gateway", "simulate_action", R2R_REPORTING, case_id=case_id, step_item_id=step["id"],
            action_type="disclosure_package.prepare",
            payload={"statements_version_id": version_id, "schedule_ids": list(schedules),
                     "narrative_sections": sections})

    async def disclosure_submit(self, case_id: str, version_id: str) -> dict[str, Any]:
        """RA-4b, step 12: read each schedule of the checklist and submit the package; it waits for the controller."""
        step = await self.r2r_step(case_id, "disclosure_preparation", R2R_REPORTING)
        for name in DISCLOSURE_SCHEDULES:
            await self.ok("erp", "get_disclosure_schedule",
                          {"schedule": name, "statements_version_id": version_id})
        done = await self.gateway_submit(
            case_id, step, "disclosure_package.prepare",
            {"statements_version_id": version_id, "schedule_ids": list(DISCLOSURE_SCHEDULES),
             "narrative_sections": disclosure_sections(version_id)},
            "Disclosure package of the checklist schedules; every figure is a reference.", R2R_REPORTING)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        return {**done, "step_item": step, "action_id": done["simulated"]["action_id"]}

    async def disclosure_finish(self, case_id: str, submitted: dict[str, Any]) -> dict[str, Any]:
        """RA-4b, step 12: the controller approves, the agent resumes, executes and records the facts."""
        step, action_id = submitted["step_item"], submitted["action_id"]
        self.approve((await self.approval_of(case_id))["id"], CONTROLLER)
        await self.ok("gateway", "get_action", {"action_id": action_id})
        current = await self.step_of(case_id, "disclosure_preparation")
        await self.write("tracker", "transition_item", R2R_REPORTING, item_id=step["id"], to_status="in_progress",
                         expected_version=current["version"], note="approval granted, resuming")
        await self.write("tracker", "claim_item", R2R_REPORTING, item_id=step["id"], lease_minutes=20)
        executed = await self.execute_as(R2R_REPORTING, action_id)
        assert executed.get("state") == "verified", executed
        package_id = executed["erp_refs"]["document_id"]
        package = (await self.ok("erp", "get_document", {"doc_type": "disclosure_package",
                                                          "doc_id": package_id}))["document"]
        await self.r2r_finish(case_id, step, {"disclosure": {
            "package_id": package_id, "figures_tied": submitted["simulated"]["derived"]["figures_tied"],
            "open_items": len(package["open_items"])}}, f"disclosure package {package_id}", R2R_REPORTING)
        return {"executed": executed, "package": package,
                "step": await self.step_of(case_id, "disclosure_preparation"),
                "evidence": await self.evidence_of(case_id, "disclosure_preparation")}

    async def signoff_submit(
        self, case_id: str, version_id: str, package_id: str, step: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """RA-5, step 13: simulate and submit the sign-off; it waits for the controller.

        ``step`` is the already claimed step when the request is made again.
        """
        step = step or await self.r2r_step(case_id, "review_approval", R2R_SIGNOFF)
        done = await self.gateway_submit(
            case_id, step, "financial_statements.sign_off",
            {"statements_version_id": version_id, "disclosure_package_id": package_id},
            f"Close of {PERIOD}: sign statements {version_id} and disclosure {package_id}; the steps before this one "
            "are done or skipped and the independent review of the statements passed.", R2R_SIGNOFF)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        return {**done, "step_item": step, "action_id": done["simulated"]["action_id"]}

    async def signoff_resume(
        self, case_id: str, submitted: dict[str, Any], step_id: str = "review_approval"
    ) -> dict[str, Any]:
        """The approval of the request was decided: the sign-off role takes the step up again."""
        step = submitted["step_item"]
        await self.ok("gateway", "get_action", {"action_id": submitted["action_id"]})
        current = await self.step_of(case_id, step_id)
        await self.write("tracker", "transition_item", R2R_SIGNOFF, item_id=step["id"], to_status="in_progress",
                         expected_version=current["version"], note="approval decided, resuming")
        return (await self.write("tracker", "claim_item", R2R_SIGNOFF, item_id=step["id"], lease_minutes=20))["item"]

    async def signoff_finish(self, case_id: str, step: dict[str, Any], document_id: str) -> dict[str, Any]:
        """RA-5, step 13: read the sign-off and record its facts."""
        signoff = (await self.ok("erp", "get_document", {"doc_type": "statements_signoff",
                                                          "doc_id": document_id}))["document"]
        await self.r2r_finish(case_id, step, {"signoff": {
            "id": document_id, "signed_by_role": signoff["signed_role"], "signed_at": signoff["signed_at"]}},
            f"sign-off {document_id}", R2R_SIGNOFF)
        return {"signoff": signoff, "step": await self.step_of(case_id, "review_approval"),
                "evidence": await self.evidence_of(case_id, "review_approval")}

    async def close_through_signoff(self, case_id: str, *, certify_data: bool = True) -> dict[str, str]:
        """Steps 1 to 13 along the normal path (9 and 10 skipped), the controller approving where asked."""
        run_id, version_id = await self.close_through_statements(case_id, certify_data=certify_data)
        package = await self.disclosure_finish(case_id, await self.disclosure_submit(case_id, version_id))
        submitted = await self.signoff_submit(case_id, version_id, package["package"]["id"])
        self.approve((await self.approval_of(case_id))["id"], CONTROLLER)
        step = await self.signoff_resume(case_id, submitted)
        executed = await self.execute_as(R2R_SIGNOFF, submitted["action_id"])
        assert executed.get("state") == "verified", executed
        signoff_id = executed["erp_refs"]["document_id"]
        await self.signoff_finish(case_id, step, signoff_id)
        return {"run_id": run_id, "signoff_id": signoff_id}

    async def simulate_audit_package(self, case_id: str, step: dict[str, Any], run_id: str) -> dict[str, Any]:
        """RA-5a-2, step 14: one simulation of the audit package, without submitting it."""
        return await self.write("gateway", "simulate_action", R2R_CLOSE, case_id=case_id, step_item_id=step["id"],
                                action_type="audit_package.assemble", payload={"close_run_id": run_id})

    async def audit_package(self, case_id: str, step: dict[str, Any], run_id: str) -> dict[str, Any]:
        """RA-5a-2, step 14: assemble the package (complete evidence, so approved by policy) and finish the step."""
        done = await self.gateway_action(
            case_id, step, "audit_package.assemble", {"close_run_id": run_id},
            "Assemble the audit package of the close: the statements are signed off.")
        package_id = done["executed"]["erp_refs"]["document_id"]
        package = (await self.ok("erp", "get_document", {"doc_type": "audit_package", "doc_id": package_id}))["document"]
        derived = done["simulated"]["derived"]
        await self.r2r_finish(case_id, step, {"audit": {
            "package_id": package_id, "evidence_completeness_pct": float(derived["evidence_completeness_pct"]),
            "chain_valid": derived["chain_valid"]}}, f"audit package {package_id}")
        return {**done, "package": package, "step": await self.step_of(case_id, "audit_evidence")}

    async def close_through_audit_package(self, case_id: str) -> dict[str, str]:
        """Steps 1 to 14 along the normal path; the close run, sign-off and audit package ids."""
        done = await self.close_through_signoff(case_id)
        step = await self.r2r_step(case_id, "audit_evidence")
        assembled = await self.audit_package(case_id, step, done["run_id"])
        return {**done, "package_id": assembled["package"]["id"]}

    async def simulate_publish(
        self, case_id: str, step: dict[str, Any], signoff_id: str, package_id: str, audience: str = "management"
    ) -> dict[str, Any]:
        """RA-5b, step 15: one simulation of the publication, without submitting it."""
        return await self.write(
            "gateway", "simulate_action", R2R_SIGNOFF, case_id=case_id, step_item_id=step["id"],
            action_type="financial_report.publish",
            payload={"signoff_id": signoff_id, "audit_package_id": package_id, "audience": audience})

    async def publish_submit(
        self, case_id: str, step: dict[str, Any], signoff_id: str, package_id: str
    ) -> dict[str, Any]:
        """RA-5b, step 15: simulate and submit the publication; it waits for the CFO."""
        done = await self.gateway_submit(
            case_id, step, "financial_report.publish",
            {"signoff_id": signoff_id, "audit_package_id": package_id, "audience": "management"},
            f"Publish the report of {PERIOD} signed off as {signoff_id}, audit package {package_id}, to management.",
            R2R_SIGNOFF)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        return {**done, "step_item": step, "action_id": done["simulated"]["action_id"]}

    async def simulate_lock(self, case_id: str, step: dict[str, Any], run_id: str) -> dict[str, Any]:
        """RA-5b, step 15: one simulation of the period lock, without submitting it."""
        return await self.write("gateway", "simulate_action", R2R_SIGNOFF, case_id=case_id, step_item_id=step["id"],
                                action_type="period.lock", payload={"close_run_id": run_id})

    async def lock_submit(self, case_id: str, step: dict[str, Any], run_id: str) -> dict[str, Any]:
        """RA-5b, step 15: simulate and submit the period lock; it waits for the controller."""
        done = await self.gateway_submit(
            case_id, step, "period.lock", {"close_run_id": run_id},
            f"The report of {PERIOD} is published: lock the period of the close run {run_id}.", R2R_SIGNOFF)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        return {**done, "step_item": step, "action_id": done["simulated"]["action_id"]}

    async def reporting_finish(self, case_id: str, step: dict[str, Any], report_id: str) -> dict[str, Any]:
        """RA-5b, step 15: read the report and the period, record the facts and finish the step."""
        report = (await self.ok("erp", "get_document", {"doc_type": "financial_report",
                                                         "doc_id": report_id}))["document"]
        periods = (await self.ok("erp", "get_period", {"period": report["period"]}))["periods"]
        locked = all(p["status"] == "locked" for p in periods if p["entity_id"] in report["entities"])
        await self.r2r_finish(case_id, step, {"report": {
            "id": report_id, "published_by_role": report["authorized_role"], "published_at": report["published_at"],
            "period_locked": locked}}, f"report {report_id} published and period locked", R2R_SIGNOFF)
        return {"report": report, "periods": periods, "step": await self.step_of(case_id, "financial_reporting"),
                "evidence": await self.evidence_of(case_id, "financial_reporting")}

    def seed_foreign_close_run(self, run_id: str, case_id: str, entity: str = ENTITY) -> None:
        """Test setup, not an action: a close run of another case, written straight into the ERP database."""
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(database)) as con:
            con.execute("INSERT INTO close_runs (id, case_id, period, entities, status, started_at) "
                        "VALUES (?, ?, ?, ?, 'completed', '2026-11-01T00:00:00Z')",
                        (run_id, case_id, PERIOD, f'["{entity}"]'))
            con.commit()

    async def open_r2r_step(self, case_id: str, step_id: str) -> dict[str, Any]:
        """The R2R orchestrator opens a step and leaves it ready (no role claims it)."""
        opened = await self.write("tracker", "create_item", R2R_BOSS, type="step", case_id=case_id,
                                  fields={"step_id": step_id}, idempotency_key=f"{case_id}:{step_id}")
        assert opened["item"]["status"] == "ready", opened
        return opened["item"]

    async def skip_when_single_entity(self, case_id: str, step: dict[str, Any], *, decide: bool = True) -> dict[str, Any]:
        """RA-4a-1: the orchestrator cancels the open ``step`` with outcome=skipped, after recording why.

        The decision cites the case facts the skip rests on (``close.is_group`` and ``cutoff.close_run_id``); without
        it the evidence of a skipped step is incomplete (R2, R7). Returns the raw answer of the transition, because a
        refusal is data for the caller.
        """
        step_id = step["step_id"]
        if decide:
            await self.decision_for(
                case_id, step_id, R2R_BOSS,
                "The close covers one entity (close.is_group is false) in the close run of cutoff.close_run_id; "
                "there is nothing to reconcile between entities or to consolidate.",
                ["case.close.is_group", "case.cutoff.close_run_id"])
        current = await self.step_of(case_id, step_id)
        return await self.call("tracker", "transition_item", {
            "actor": R2R_BOSS, "run_id": RUN_ID, "item_id": step["id"], "to_status": "cancelled",
            "expected_version": current["version"], "outcome": "skipped",
            "note": f"{step_id}: single-entity close, skipped"})

    async def set_close_run_fact(self, case_id: str, close_run_id: str) -> None:
        """The close role overwrites ``cutoff.close_run_id`` (a writable case fact)."""
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", R2R_CLOSE, case_id=case_id,
                         patch={"cutoff": {"close_run_id": close_run_id}}, expected_version=case["version"])
