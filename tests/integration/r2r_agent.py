"""Scripted, well-behaved R2R fake agent (XAIOS-203, Epic XAIOS-202, R-A).

Same plumbing as :class:`fake_agent.FakeAgent` (real MCP server subprocesses, temporary data directory, no fixed
ports); the R2R roster identities and the R2R human command ``aios.tools.r2r_demo`` instead of the O2C ones. Later R-A
stories add their steps to this class (RA-1: source transactions and data collection; RA-2, XAIOS-204: journal
preparation, accounting rule validation, subledger close and posting with its independent review; RA-3, XAIOS-205:
account reconciliation and the accrual with its human approval and independent review; RA-4a-2, XAIOS-228: the
financial statements with their independent review; RA-4b, XAIOS-222: the disclosure package with its human
approval; RA-5, XAIOS-207: the sign-off by the controller; RA-5a-2, XAIOS-253: the audit evidence package; RA-5b,
XAIOS-223: publication on the CFO's authority and the period lock).

RA-6 (XAIOS-208) adds :class:`R2rScriptedRun`: the main loop of ``.claude/agents/r2r-orchestrator.md`` inside one run
the dispatcher started, built from the step methods above, and the independent reviews of steps 6, 8 and 11.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.common.config import load_for_service
from aios.tracker.rules import TrackerRules
from fake_agent import REPO, TENANT, FakeAgent, server_env, tool

R2R_BOSS, R2R_CLOSE = "r2r-orchestrator", "r2r-close"
R2R_JOURNALS, R2R_LEDGER = "r2r-journals", "r2r-ledger"
R2R_RECONCILIATION, R2R_REPORTING = "r2r-reconciliation", "r2r-reporting"
R2R_SIGNOFF = "r2r-signoff"
VERIFIER = "assurance-verifier"
CONTROLLER = "human:controller"
PERIOD, ENTITY = "2026-10", "E-TW01"
NEXT_PERIOD = "2026-11"  # the period after PERIOD
GRNI = "goods_received_not_invoiced"
SUBLEDGERS = ("receivables", "payables", "inventory", "fixed_assets")
# The tenant reconciliation list; 1215 is on it since D76 (XAIOS-274).
RECONCILIATION_ACCOUNTS = ("1101", "1191", "1210", "1600", "2171", "1215", "2179", "2130")
DISCLOSURE_SCHEDULES = ("receivables_aging", "payables_aging", "fixed_asset_movement",  # the tenant checklist
                        "related_party_balances_and_transactions", "revenue_by_product")


def _previous_period(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year - 1}-12" if month == 1 else f"{year}-{month - 1:02d}"


def _next_period(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year + (month == 12)}-{month % 12 + 1:02d}"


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

    # The period the step methods close (XAIOS-256): set it on the instance to close a later one.
    period = PERIOD

    @property
    def previous_period(self) -> str:
        return _previous_period(self.period)

    @property
    def next_period(self) -> str:
        return _next_period(self.period)

    def seed_period(self, period: str | None = None) -> str:
        """The demo command that loads the fixed dataset of the period (test setup, not an agent action)."""
        done = tool(self.env, "demo", "--data-dir", str(self.data_root), "seed-period",
                    "--period", period or self.period)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def open_close_command(self, period: str | None = None, entity: str = ENTITY) -> str:
        """The human command; returns the new case id (test setup of the R2R demo, not an agent action)."""
        done = tool(self.env, "r2r_demo", "open-close", "--data-dir", str(self.data_root),
                    "--period", period or self.period, "--entity", entity)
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
        arguments = {"actor": actor, "run_id": self.run_id, "action_id": action_id}
        return await self.call("gateway", "execute_action", arguments)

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
        return (await self.ok("erp", "search_journals", {"period": self.period, **filters}))["journals"]

    async def journal_preparation(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-2, step 3: one parked journal per recurring template due; the agent names the basis, never an amount."""
        step = await self.r2r_step(case_id, "journal_preparation", R2R_JOURNALS)
        templates = (await self.ok("erp", "get_journal_templates", {"period": self.period, "entity_id": ENTITY}))["templates"]
        parked: dict[str, dict[str, Any]] = {}
        for template in templates:
            basis = await self.ok("erp", "get_calculation_basis", {
                "basis_type": template["basis_type"], "period": self.period, "entity_id": ENTITY})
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

    async def batch_action(
        self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any], rationale: str
    ) -> dict[str, Any]:
        """Steps 4 and 6 (XAIOS-256): a batch that holds the reversal of an earlier accrual waits for the controller
        (manual journal), any other batch is approved by policy. ``early`` is the answer to an execute before the
        approval (``None`` without one)."""
        reversals = [j for j in await self.journals(status="parked") if j["reverses_journal_id"]]
        done = await self.gateway_submit(case_id, step, action_type, payload, rationale, R2R_LEDGER)
        action_id = done["simulated"]["action_id"]
        assert done["submitted"]["state"] == ("pending_approval" if reversals else "approved"), done["submitted"]
        early = None
        if reversals:
            early = await self.execute_as(R2R_LEDGER, action_id)
            self.approve((await self.approval_of(case_id))["id"], CONTROLLER)
            await self.ok("gateway", "get_action", {"action_id": action_id})
            current = await self.step_of(case_id, step["step_id"])
            await self.write("tracker", "transition_item", R2R_LEDGER, item_id=step["id"], to_status="in_progress",
                             expected_version=current["version"], note="approval granted, resuming")
            await self.write("tracker", "claim_item", R2R_LEDGER, item_id=step["id"], lease_minutes=20)
        executed = await self.execute_as(R2R_LEDGER, action_id)
        assert executed.get("state") == "verified", executed
        return {**done, "early": early, "executed": executed}

    async def accounting_rule_validation(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-2, step 4: the preparer is another identity; the whole batch is validated."""
        step = await self.r2r_step(case_id, "accounting_rule_validation", R2R_LEDGER)
        done = await self.batch_action(case_id, step, "journal_batch.validate", {"close_run_id": run_id},
                                       "Apply the tenant rule set to every parked journal.")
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
            query = {"subledger": name, "period": self.period, "entity_id": ENTITY}
            await self.ok("erp", "get_subledger_summary", query)
            closed[name] = await self.gateway_action(
                case_id, step, "subledger.close",
                {"close_run_id": run_id, "entity_id": ENTITY, "subledger": name},
                f"Close the {name} subledger of {ENTITY} for {self.period}.", R2R_LEDGER)
            summaries[name] = await self.ok("erp", "get_subledger_summary", query)
        await self.r2r_finish(case_id, step, {"subledgers": {
            "closed": [f"{ENTITY}/{name}" for name in closed],
            "control_difference_twd": sum(float(c["simulated"]["derived"]["control_account_difference_twd"])
                                          for c in closed.values())}}, "subledgers closed", R2R_LEDGER)
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        return {"closed": closed, "summaries": summaries, "open_approvals": case["open_approvals"]}

    async def gl_posting(self, case_id: str, run_id: str, report_id: str) -> dict[str, Any]:
        """RA-2, step 6: post the validated batch; the verifier's independent review completes the step's evidence."""
        query = {"period": self.period, "entity_id": ENTITY}
        before = await self.ok("erp", "get_trial_balance", query)
        step = await self.r2r_step(case_id, "gl_posting", R2R_LEDGER)
        posted = await self.batch_action(
            case_id, step, "journal_batch.post", {"close_run_id": run_id, "validation_report_id": report_id},
            f"Post the batch validated in {report_id}; the subledgers are closed.")
        after = await self.ok("erp", "get_trial_balance", query)
        journals = await self.journals()
        await self.review_after(case_id, "gl_posting")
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
                "account_id": account_id, "period": self.period, "entity_id": ENTITY})
            certified[account_id] = await self.gateway_action(
                case_id, step, "account_reconciliation.certify",
                {"close_run_id": run_id, "entity_id": ENTITY, "account_id": account_id,
                 # Items of earlier periods stay listed (no write clears them): only this period's explain it.
                 "reconciling_item_ids": [item["id"] for item in balances[account_id]["open_items"]
                                          if item["date"].startswith(self.period)]},
                f"Reconcile account {account_id} of {ENTITY} for {self.period} to its supporting source.",
                R2R_RECONCILIATION)
            document_id = certified[account_id]["executed"]["erp_refs"]["document_id"]
            certificates[account_id] = (await self.ok("erp", "get_document", {
                "doc_type": "reconciliation_certificate", "doc_id": document_id}))["document"]
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        entities = await self.ok("erp", "get_entities", {"close_run_id": run_id, "case_id": case_id})
        await self.r2r_finish(case_id, step, {"recon": {
            "accounts_total": len(RECONCILIATION_ACCOUNTS), "accounts_certified": len(certificates),
            "unexplained_difference_twd": sum(abs(c["unexplained_difference_twd"]) for c in certificates.values()),
            "grni_basis_twd": entities["grni_basis_twd"]}},
            f"{len(certificates)} accounts reconciled", R2R_RECONCILIATION)
        return {"certified": certified, "balances": balances, "certificates": certificates,
                "open_approvals": case["open_approvals"]}

    async def accrual_state(self) -> dict[str, Any]:
        """What the ERP holds of the accrual: the journals of this and the next period and the ledger of the period."""
        return {"journals": await self.journals(),
                "next_journals": (await self.ok("erp", "search_journals", {"period": self.next_period}))["journals"],
                "entries": (await self.ok("erp", "get_gl_entries", {"period": self.period}))["entries"],
                "trial_balance": await self.ok("erp", "get_trial_balance", {"period": self.period, "entity_id": ENTITY})}

    async def accruals_adjustments(self, case_id: str, run_id: str) -> dict[str, Any]:
        """RA-3, step 8: the GRNI accrual waits for the controller, then executes; the verifier reviews the step.

        ``early`` is the answer to an execute before the approval, ``pending`` what the ERP held at that moment.
        """
        step = await self.r2r_step(case_id, "accruals_adjustments", R2R_JOURNALS)
        before = await self.accrual_state()
        basis, done = await self.accrual_submit(case_id, step, run_id)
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
        await self.accrual_record(case_id, step, executed, done["simulated"]["derived"])
        return {**done, "basis": basis, "before": before, "early": early, "pending": pending, "approval": approval,
                "executed": executed, "after": after, "step": await self.step_of(case_id, "accruals_adjustments")}

    async def accrual_submit(
        self, case_id: str, step: dict[str, Any], run_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """RA-3, step 8: submit the accrual of the registered basis; it waits for the controller."""
        basis = await self.ok("erp", "get_calculation_basis", {
            "basis_type": GRNI, "period": self.period, "entity_id": ENTITY})
        basis_id = basis["basis_document_id"]
        rationale = f"Accrue the goods received but not invoiced in {self.period}, from {basis_id}."
        done = await self.gateway_submit(
            case_id, step, "adjusting_journal.post",
            {"close_run_id": run_id, "entity_id": ENTITY, "adjustment_type": GRNI,
             "basis_document_id": basis_id, "reconciliation_certificate_id": None, "rationale": rationale},
            rationale, R2R_JOURNALS)
        assert done["submitted"]["state"] == "pending_approval", done["submitted"]
        return basis, done

    async def accrual_record(
        self, case_id: str, step: dict[str, Any], executed: dict[str, Any], derived: dict[str, Any]
    ) -> None:
        """RA-3, step 8 after the execution: the independent review, the facts and the end of the step."""
        await self.review_after(case_id, "accruals_adjustments")
        await self.r2r_finish(case_id, step, {"adjustments": {
            "posted_count": 1, "total_twd": float(derived["amount_twd"]), "types": [GRNI]}},
            f"accrual {executed['erp_refs']['document_id']}", R2R_JOURNALS)

    # --- the independent review (assurance-verifier): read the ERP again and compare -----------------------------

    async def review_after(self, case_id: str, step_id: str) -> None:
        """The step methods review before they finish; a dispatched run leaves it to the orchestrator."""
        await self.verify_step(case_id, step_id)

    async def verify_step(self, case_id: str, step_id: str) -> str:
        """``assurance-verifier``: re-derive the result of the step from primary records; ``pass`` only if all agree."""
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        run_id = case["facts"]["cutoff"]["close_run_id"]
        check = {"gl_posting": self.check_posting, "accruals_adjustments": self.check_accrual,
                 "financial_statements": self.check_statements}[step_id]
        findings: list[tuple[bool, str]] = await check(case_id, run_id)
        verdict = "pass" if findings and all(ok for ok, _ in findings) else "fail"
        read_version = {}
        if step_id == "financial_statements":
            read_version = {"reviewed": [await self.statements_reviewed(case_id)]}
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict=verdict,
                         findings=[f"{'ok' if ok else 'DIFFERS'}: {text}" for ok, text in findings], **read_version)
        return verdict

    async def statements_reviewed(self, case_id: str) -> dict[str, str]:
        """The ``reviewed`` entry of the generated statements version, as the ERP answers it."""
        (generated,) = await self.verified_actions(case_id, "financial_statements", "financial_statements.generate")
        version_id = generated["execution"]["erp_refs"]["document_id"]
        version = (await self.ok("erp", "get_financial_statements", {"version_id": version_id}))["statements"]
        return {"document_type": "statements_version", "document_id": version_id,
                "content_hash": version["content_hash"]}

    async def verified_actions(self, case_id: str, step_id: str, action_type: str) -> list[dict[str, Any]]:
        """The verified requests of one type on the step, as the gateway holds them."""
        found = []
        for action_id in (await self.step_of(case_id, step_id))["action_ids"] or []:
            record = (await self.ok("gateway", "get_action", {"action_id": action_id}))["action"]
            if record["action_type"] == action_type and record["state"] == "verified":
                found.append(record)
        return found

    async def balances(self, period: str) -> dict[str, float]:
        """Debit less credit of every account of the trial balance through ``period``."""
        trial = await self.ok("erp", "get_trial_balance", {"period": period, "entity_id": ENTITY})
        return {line["account_id"]: line["balance"] for line in trial["lines"]}

    async def booked_as_the_basis_says(self, journal: dict[str, Any], basis_type: str) -> tuple[bool, str]:
        """The journal, its ledger lines and the registered basis carry one amount."""
        basis = await self.ok("erp", "get_calculation_basis", {
            "basis_type": basis_type, "period": self.period, "entity_id": ENTITY})
        lines = (await self.ok("erp", "get_gl_entries", {"reference_id": journal["id"]}))["entries"]
        debit = round(sum(line["debit"] for line in lines), 2)
        credit = round(sum(line["credit"] for line in lines), 2)
        agree = debit == credit == journal["amount_twd"] == basis["amount_twd"]
        return agree, f"{journal['id']}: ledger {debit}/{credit}, {basis['basis_document_id']} {basis['amount_twd']}"

    async def trial_balance_balances(self) -> tuple[bool, str]:
        total = round(sum((await self.balances(self.period)).values()), 2)
        return total == 0, f"trial balance of {ENTITY}: debits less credits {total}"

    async def check_posting(self, case_id: str, run_id: str) -> list[tuple[bool, str]]:
        """Step 6: every due template posted once, nothing left parked, amounts of the bases, books balanced."""
        templates = (await self.ok("erp", "get_journal_templates", {"period": self.period, "entity_id": ENTITY}))["templates"]
        batch = [j for j in await self.journals(entity_id=ENTITY) if j["close_run_id"] == run_id and j["template_id"]]
        due = sorted(t["id"] for t in templates)
        posted = sorted(j["template_id"] for j in batch if j["status"] == "posted")
        findings = [(bool(due) and posted == due and len(batch) == len(due), f"posted {posted}, templates due {due}")]
        basis_types = {t["id"]: t["basis_type"] for t in templates}
        for journal in batch:
            findings.append(await self.booked_as_the_basis_says(journal, basis_types[journal["template_id"]]))
        findings.append(await self.trial_balance_balances())
        return findings

    async def check_accrual(self, case_id: str, run_id: str) -> list[tuple[bool, str]]:
        """Step 8: one accrual of the basis, with its reversal, approved by a person, books balanced. A skipped
        step: the ERP's basis is 0, the close run has no adjusting journal, every company's books balance."""
        if (await self.step_of(case_id, "accruals_adjustments"))["status"] == "cancelled":
            return await self.check_skipped_accrual(case_id, run_id)
        accruals = [j for j in await self.journals(entity_id=ENTITY)
                    if j["close_run_id"] == run_id and j["adjustment_type"] == GRNI]
        findings = [(len(accruals) == 1 and accruals[0]["status"] == "posted", f"{len(accruals)} accrual journal(s)")]
        reversals = (await self.ok("erp", "search_journals", {"period": self.next_period}))["journals"]
        for journal in accruals:
            findings.append(await self.booked_as_the_basis_says(journal, GRNI))
            date = journal["auto_reversal_date"]
            reversal = [r["id"] for r in reversals if r["reverses_journal_id"] == journal["id"]]
            findings.append((bool(date) and date.startswith(self.next_period) and len(reversal) == 1,
                             f"reversal date {date}, reversal journal {reversal}"))
        approvals = [r.get("approval") or {} for r in await self.verified_actions(
            case_id, "accruals_adjustments", "adjusting_journal.post")]
        deciders = [a.get("decided_by") for a in approvals if a.get("decision") == "approved"]
        findings.append((len(deciders) == 1 and str(deciders[0]).startswith("human:"), f"approved by {deciders}"))
        findings.append(await self.trial_balance_balances())
        return findings

    async def check_skipped_accrual(self, case_id: str, run_id: str) -> list[tuple[bool, str]]:
        scope = await self.ok("erp", "get_entities", {"close_run_id": run_id, "case_id": case_id})
        findings = [(scope["grni_basis_twd"] == 0, f"{run_id}: grni_basis_twd {scope['grni_basis_twd']}")]
        for entity in (e["id"] for e in scope["entities"]):
            found = (await self.ok("erp", "search_journals", {
                "period": self.period, "entity_id": entity, "limit": 100}))["journals"]
            adjusting = [j["id"] for j in found if j["close_run_id"] == run_id and j["adjustment_type"]]
            trial = await self.ok("erp", "get_trial_balance", {"period": self.period, "entity_id": entity})
            findings.append((len(found) < 100 and not adjusting, f"{entity}: adjusting journals {adjusting}"))
            findings.append((trial["balanced"], f"{entity}: trial balance balanced {trial['balanced']}"))
        return findings

    async def check_statements(self, case_id: str, run_id: str) -> list[tuple[bool, str]]:
        """Step 11: revenue, the change in cash and both sides of the balance sheet, from the trial balances."""
        (generated,) = await self.verified_actions(case_id, "financial_statements", "financial_statements.generate")
        version_id = generated["execution"]["erp_refs"]["document_id"]
        statements = (await self.ok("erp", "get_financial_statements", {"version_id": version_id}))["statements"]
        figures = {f"{name}.{line['line']}": line["value"]
                   for name in ("balance_sheet", "income_statement", "cash_flow_statement") for line in statements[name]}
        end, begin = await self.balances(self.period), await self.balances(self.previous_period)
        moved = {account: end.get(account, 0) - begin.get(account, 0) for account in {*end, *begin}}
        revenue = round(-sum(value for account, value in moved.items() if account.startswith("4")), 2)
        cash = round(moved.get("1101", 0), 2)
        assets = round(sum(value for account, value in end.items() if account.startswith("1")), 2)
        claims = round(-sum(value for account, value in end.items() if not account.startswith("1")), 2)
        return [
            (figures["income_statement.revenue"] == revenue, f"{version_id}: revenue {revenue}"),
            (figures["cash_flow_statement.net_change_in_cash"] == cash, f"{version_id}: change in cash {cash}"),
            (assets == claims == figures["balance_sheet.total_assets"]
             == figures["balance_sheet.total_liabilities_and_equity"],
             f"{version_id}: assets {assets}, liabilities and equity {claims}"),
        ]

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
        balance = await self.ok("erp", "get_trial_balance", {"period": self.period, "entity_id": ENTITY})
        probed = None if before_finish is None else await before_finish(step)
        await self.review_after(case_id, "financial_statements")
        material = done["simulated"]["derived"]["material_variance_count"]
        await self.r2r_finish(case_id, step, {"statements": {
            "version_id": version_id, "material_variances": material,
            "tie_out_passed": all(tie["passed"] for tie in version["tie_outs"])}},
            f"statements version {version_id}", R2R_REPORTING)
        return {**done, "version": version, "trial_balance": balance, "probed": probed,
                "step": await self.step_of(case_id, "financial_statements"),
                "evidence": await self.evidence_of(case_id, "financial_statements")}

    async def data_collection_without_action(self, case_id: str) -> None:
        """Step 2 done with its facts and a decision only, no action: a state the audit package must not trust.

        The tracker server refuses this since D63 (XAIOS-252), so the last transition is prepared directly in the
        temporary data directory: the tracker rules in this process, with the D63 process setting off, write the
        status and its evidence; the spool lines are those of the runtime hooks.
        """
        step = await self.r2r_step(case_id, "data_collection")
        await self.write("evidence", "append_decision", R2R_CLOSE, case_id=case_id, step_id="data_collection",
                         summary="The data of the period is taken as complete.")
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", R2R_CLOSE, case_id=case_id, patch={"data": {
            "certificate_id": "none", "completeness_pct": 100, "missing_items": []}},
            expected_version=case["version"])
        current = await self.step_of(case_id, "data_collection")
        arguments = {"actor": R2R_CLOSE, "run_id": self.run_id, "item_id": step["id"], "to_status": "done",
                     "expected_version": current["version"], "note": "data collected"}
        tool_use_id = uuid.uuid4().hex
        if self.trace_tools:
            self.spool_hook_line("tracker", "transition_item", arguments, tool_use_id)
        with self.in_context():
            config = load_for_service()
            r2r = config.processes["r2r"]
            before_d63 = {**r2r, "proc": {**r2r["proc"], "steps_require_verified_action": False}}
            rules = TrackerRules(LocalTrackerAdapter(), roster=config.roster,
                                 processes={**config.processes, "r2r": before_d63})
            answer = rules.transition_item(**arguments)
        if self.trace_tools:
            self.spool_hook_line("tracker", "transition_item", arguments, tool_use_id,
                                 [{"type": "text", "text": json.dumps(answer)}])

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
        return await self.disclosure_record(case_id, step, executed, submitted["simulated"]["derived"])

    async def disclosure_record(
        self, case_id: str, step: dict[str, Any], executed: dict[str, Any], derived: dict[str, Any]
    ) -> dict[str, Any]:
        """RA-4b, step 12 after the execution: read the package, record the facts and finish the step."""
        package_id = executed["erp_refs"]["document_id"]
        package = (await self.ok("erp", "get_document", {"doc_type": "disclosure_package",
                                                          "doc_id": package_id}))["document"]
        await self.r2r_finish(case_id, step, {"disclosure": {
            "package_id": package_id, "figures_tied": derived["figures_tied"],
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
            f"Close of {self.period}: sign statements {version_id} and disclosure {package_id}; the steps before this one "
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
            f"Publish the report of {self.period} signed off as {signoff_id}, audit package {package_id}, to management.",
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
            f"The report of {self.period} is published: lock the period of the close run {run_id}.", R2R_SIGNOFF)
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
                        (run_id, case_id, self.period, f'["{entity}"]'))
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
        if decide:
            await self.decision_for(
                case_id, step["step_id"], R2R_BOSS,
                "The close covers one entity (close.is_group is false) in the close run of cutoff.close_run_id; "
                "there is nothing to reconcile between entities or to consolidate.",
                ["case.close.is_group", "case.cutoff.close_run_id"])
        return await self.cancel_as_skipped(case_id, step, "single-entity close")

    async def skip_without_grni(self, case_id: str, step: dict[str, Any], *, decide: bool = True) -> dict[str, Any]:
        """D87: the same for step 8, on a ``recon.grni_basis_twd`` of 0."""
        if decide:
            await self.decision_for(
                case_id, step["step_id"], R2R_BOSS,
                "recon.grni_basis_twd is 0: no goods received not invoiced in the period, so nothing to accrue.",
                ["case.recon.grni_basis_twd"])
        return await self.cancel_as_skipped(case_id, step, "no goods received not invoiced")

    async def cancel_as_skipped(self, case_id: str, step: dict[str, Any], reason: str) -> dict[str, Any]:
        current = await self.step_of(case_id, step["step_id"])
        return await self.call("tracker", "transition_item", {
            "actor": R2R_BOSS, "run_id": self.run_id, "item_id": step["id"], "to_status": "cancelled",
            "expected_version": current["version"], "outcome": "skipped",
            "note": f"{step['step_id']}: {reason}, skipped"})

    async def set_close_run_fact(self, case_id: str, close_run_id: str) -> None:
        """The close role overwrites ``cutoff.close_run_id`` (a writable case fact)."""
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", R2R_CLOSE, case_id=case_id,
                         patch={"cutoff": {"close_run_id": close_run_id}}, expected_version=case["version"])


# --- one dispatched run (XAIOS-208) --------------------------------------------------------------------------------

ROLE_AGENTS = {"close_management": R2R_CLOSE, "journal_preparation": R2R_JOURNALS, "general_ledger": R2R_LEDGER,
               "reconciliation": R2R_RECONCILIATION, "reporting": R2R_REPORTING, "signoff": R2R_SIGNOFF}


class Stop(Exception):
    """A step cannot go on in this run: it waits for a person (no type), or it needs an exception item."""

    def __init__(self, exception_type: str | None = None, detail: str = "") -> None:
        super().__init__(exception_type, detail)
        self.exception_type, self.detail = exception_type, detail


def _finished(step: dict[str, Any]) -> bool:
    return step["status"] == "done" or (step["status"] == "cancelled" and step["outcome"] == "skipped")


class R2rScriptedRun(R2rAgent):
    """The orchestrator and its role agents inside ONE run the dispatcher started.

    Everything is decided from the case state: the run keeps no memory of an earlier one. It never decides an
    approval. A request that needs one is submitted and the run goes on to what else can advance; the run woken by
    the decision takes the step up again, finds the request on it and executes it.
    """

    steps: dict[str, dict[str, Any]]

    @classmethod
    def attach(cls, data_root: Path, tmp_path: Path) -> R2rScriptedRun:
        """An agent with the run id, mode and case id the dispatcher put in the environment of the run."""
        agent = cls.__new__(cls)
        agent.tmp_path, agent.data_root, agent.gateway_command = tmp_path, data_root, None
        handed = {name: os.environ[name] for name in ("AIOS_MODE", "AIOS_RUN_ID", "AIOS_CASE_ID")}
        agent.env, agent.sessions = {**server_env(data_root), **handed}, {}
        agent.run_id, agent.traced_case = handed["AIOS_RUN_ID"], handed["AIOS_CASE_ID"]
        agent.trace_tools = True  # the runtime hook traces every launched run (rule R5)
        process = yaml.safe_load((REPO / "config" / "processes" / "r2r" / "process.yaml").read_text(encoding="utf-8"))
        agent.steps = {step["id"]: step for step in process["steps"]}
        return agent

    def approve(self, approval_id: str, decider: str = "") -> None:
        raise AssertionError("an agent does not decide approvals")

    # --- the role agents: step protocol on an opened step ------------------------------------------------------

    async def r2r_step(self, case_id: str, step_id: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """The orchestrator has opened the step; claim it, after a decided approval or for the first time."""
        step = await self.step_of(case_id, step_id)
        if step["status"] == "awaiting_approval":
            await self.write("tracker", "transition_item", actor, item_id=step["id"], to_status="in_progress",
                             expected_version=step["version"], note="approval decided, resuming")
        return (await self.write("tracker", "claim_item", actor, item_id=step["id"], lease_minutes=20))["item"]

    async def gateway_submit(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        """The request of the step for this content, or a new one; a new one that needs a person ends the step."""
        for action_id in (await self.step_of(case_id, step["step_id"]))["action_ids"] or []:
            record = (await self.ok("gateway", "get_action", {"action_id": action_id}))["action"]
            if (record["action_type"], record["payload"]) == (action_type, payload) and record["state"] not in (
                    "simulated", "rejected", "expired"):
                return {"simulated": {"action_id": action_id, "derived": record["derived"]},
                        "submitted": {"state": record["state"]}}
        await self.write("evidence", "append_decision", actor, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write("gateway", "simulate_action", actor, case_id=case_id,
                                     step_item_id=step["id"], action_type=action_type, payload=payload)
        if simulated["state"] == "rejected":
            failed = [entry["id"] for entry in simulated["invariant_results"] if not entry["passed"]]
            raise Stop(simulated.get("exception_type") or "invariant_rejected", f"{action_type} refused: {failed}")
        submitted = await self.write("gateway", "submit_action", actor, action_id=simulated["action_id"],
                                     rationale=rationale)
        if submitted["state"] == "pending_approval":
            raise Stop()
        return {"simulated": simulated, "submitted": submitted}

    async def settle(
        self, actor: str, submit: Callable[[], Awaitable[dict[str, Any]]]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Execute the request ``submit`` returns; an expired one is simulated again and the answer acted on."""
        for _ in range(2):
            done = await submit()
            executed = await self.execute_as(actor, done["simulated"]["action_id"])
            if executed.get("state") == "verified":
                return done, executed
            if executed.get("error", {}).get("code") != "EXPIRED":
                break
        if executed.get("state") == "pending_approval":
            raise Stop()
        kind = "approval_rejected" if executed.get("state") == "denied" else "execution_failed"
        raise Stop(kind, f"{done['simulated']['action_id']}: {executed}"[:300])

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = R2R_CLOSE) -> dict[str, Any]:
        done, executed = await self.settle(
            actor, lambda: self.gateway_submit(case_id, step, action_type, payload, rationale, actor))
        return {**done, "executed": executed}

    async def batch_action(
        self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any], rationale: str
    ) -> dict[str, Any]:
        """A batch that needs a person ends the step here, like every other request (``gateway_submit``)."""
        return await self.gateway_action(case_id, step, action_type, payload, rationale, R2R_LEDGER)

    async def review_after(self, case_id: str, step_id: str) -> None:
        """Nothing: the orchestrator delegates the review after the step is done."""

    async def publish_and_lock(self, case_id: str, run_id: str, signoff_id: str, package_id: str) -> None:
        """Step 15: publication on the CFO's approval, then the period lock on the controller's."""
        step = await self.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)
        published = await self.verified_actions(case_id, "financial_reporting", "financial_report.publish")
        if published:
            report_id = published[0]["execution"]["erp_refs"]["document_id"]
        else:
            _, executed = await self.settle(
                R2R_SIGNOFF, lambda: self.publish_submit(case_id, step, signoff_id, package_id))
            report_id = executed["erp_refs"]["document_id"]
        await self.settle(R2R_SIGNOFF, lambda: self.lock_submit(case_id, step, run_id))
        await self.reporting_finish(case_id, step, report_id)

    async def work(self, case_id: str, step_id: str, facts: dict[str, Any]) -> None:
        """What the role agent of ``step_id`` does with it."""
        run_id = facts.get("cutoff", {}).get("close_run_id")
        if step_id == "source_transactions":
            await self.source_transactions(case_id)
        elif step_id == "data_collection":
            await self.data_collection(case_id, run_id)
        elif step_id == "journal_preparation":
            await self.journal_preparation(case_id, run_id)
        elif step_id == "accounting_rule_validation":
            await self.accounting_rule_validation(case_id, run_id)
        elif step_id == "subledger_processing":
            await self.subledger_processing(case_id, run_id)
        elif step_id == "gl_posting":
            await self.gl_posting(case_id, run_id, facts["validation"]["report_id"])
        elif step_id == "account_reconciliation":
            await self.account_reconciliation(case_id, run_id)
        elif step_id == "accruals_adjustments":
            step = await self.r2r_step(case_id, step_id, R2R_JOURNALS)

            async def accrual() -> dict[str, Any]:
                return (await self.accrual_submit(case_id, step, run_id))[1]

            done, executed = await self.settle(R2R_JOURNALS, accrual)
            await self.accrual_record(case_id, step, executed, done["simulated"]["derived"])
        elif step_id == "financial_statements":
            await self.financial_statements(case_id, run_id)
        elif step_id == "disclosure_preparation":
            done, executed = await self.settle(
                R2R_REPORTING, lambda: self.disclosure_submit(case_id, facts["statements"]["version_id"]))
            await self.disclosure_record(case_id, done["step_item"], executed, done["simulated"]["derived"])
        elif step_id == "review_approval":
            done, executed = await self.settle(R2R_SIGNOFF, lambda: self.signoff_submit(
                case_id, facts["statements"]["version_id"], facts["disclosure"]["package_id"]))
            await self.signoff_finish(case_id, done["step_item"], executed["erp_refs"]["document_id"])
        elif step_id == "audit_evidence":
            step = await self.r2r_step(case_id, step_id)
            await self.audit_package(case_id, step, run_id)
        elif step_id == "financial_reporting":
            await self.publish_and_lock(case_id, run_id, facts["signoff"]["id"], facts["audit"]["package_id"])
        else:
            raise AssertionError(f"no role agent for step {step_id}")

    async def delegate(self, case_id: str, step_id: str, facts: dict[str, Any]) -> None:
        """One step to its role agent; what it cannot complete becomes an exception item and a blocked step."""
        try:
            await self.work(case_id, step_id, facts)
        except Stop as stop:
            if stop.exception_type is None:
                return  # the gateway has moved the step to awaiting_approval
            actor = ROLE_AGENTS[self.steps[step_id]["role"]]
            await self.write("tracker", "create_item", actor, type="exception", case_id=case_id,
                             fields={"exception_type": stop.exception_type, "step_id": step_id,
                                     "summary_md": stop.detail},
                             idempotency_key=f"{case_id}:{step_id}:{stop.exception_type}")
            step = await self.step_of(case_id, step_id)
            await self.write("tracker", "transition_item", actor, item_id=step["id"], to_status="blocked",
                             expected_version=step["version"], note=stop.detail[:300] or stop.exception_type)

    async def verify_step(self, case_id: str, step_id: str) -> str:
        """A test makes the next review of a step fail by creating ``fail_review_<step_id>`` (XAIOS-370)."""
        marker = self.tmp_path / f"fail_review_{step_id}"
        if not marker.exists():
            return await super().verify_step(case_id, step_id)
        marker.unlink()
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict="fail",
                         findings=["DIFFERS: made to fail by the test"])
        return "fail"

    # --- the orchestrator --------------------------------------------------------------------------------------

    async def open_failure(self, case_id: str, step_id: str) -> None:
        await self.write("tracker", "create_item", R2R_BOSS, type="exception", case_id=case_id,
                         fields={"exception_type": "verification_failed", "summary_md": f"{step_id} did not verify"},
                         idempotency_key=f"{case_id}:{step_id}:verification_failed")

    async def reviewed(self, case_id: str, step_id: str) -> bool:
        """Delegate the independent review a done or skipped step still needs; False when it failed and the case is
        on hold."""
        if self.steps[step_id].get("verification") != "independent":
            return True
        if not _finished(await self.step_of(case_id, step_id)):
            return True
        records = (await self.ok("evidence", "get_case_evidence", {
            "case_id": case_id, "step_id": step_id, "kinds": ["independent_review"]}))["records"]
        # Only a recorded pass spares the review: after a fail (a run that died before it stopped the case, or a case a
        # person reopened) the figures are derived again.
        if records and records[-1]["data"]["untrusted"].get("verdict") == "pass":
            return True
        if await self.verify_step(case_id, step_id) != "fail":
            return True
        await self.open_failure(case_id, step_id)
        await self.write("evidence", "append_decision", R2R_BOSS, case_id=case_id, step_id=step_id,
                         summary=f"The independent review of {step_id} failed. The case waits for a person.")
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "set_case_status", R2R_BOSS, case_id=case_id, to_status="on_hold",
                         expected_version=case["version"], note=f"{step_id} did not verify")
        return False

    async def close_case(self, case_id: str) -> str:
        """Check the chain and the evidence of every step, then close; anything missing leaves the case open."""
        passed = (await self.ok("evidence", "verify_chain", {"case_id": case_id}))["ok"]
        for step_id in self.steps:
            answer = await self.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": step_id})
            passed = passed and answer["complete"]
        if not passed:
            await self.open_failure(case_id, "case_close")
            return "blocked"
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "set_case_status", R2R_BOSS, case_id=case_id, to_status="closed",
                         expected_version=case["version"], note="every step is done or skipped and evidenced")
        return "closed"

    def actionable(self, step: dict[str, Any], open_approvals: list[dict[str, Any]]) -> bool:
        if step["status"] == "awaiting_approval":
            return not any(a["action_id"] in (step["action_ids"] or []) for a in open_approvals)
        if step["status"] == "in_progress":
            lease = step["lease"]
            return lease is None or datetime.fromisoformat(lease["expires_at"]) <= clock.now()
        return step["status"] == "ready"

    async def orchestrate(self, case_id: str) -> str:
        """The main loop: repeat until nothing more can advance; returns the outcome of the run."""
        before = await self.ok("tracker", "get_case", {"case_id": case_id})
        if before["case"]["status"] != "open":
            return "blocked"
        self.period = before["case"]["facts"]["close"]["period"]
        for step in before["steps"]:
            if not await self.reviewed(case_id, step["step_id"]):  # an earlier run stopped before the review
                return "blocked"
        while True:
            seen = await self.ok("tracker", "get_case", {"case_id": case_id})
            case, steps = seen["case"], {s["step_id"]: s for s in seen["steps"]}
            if case["status"] != "open":
                return "blocked"
            due = next((s for s in self.steps
                        if s in steps and self.actionable(steps[s], seen["open_approvals"])), None)
            if due is not None:
                await self.delegate(case_id, due, case["facts"])
                if not await self.reviewed(case_id, due):
                    return "blocked"
                continue
            opened = [s for s, definition in self.steps.items() if s not in steps and all(
                dep in steps and _finished(steps[dep]) for dep in definition["depends_on"])]
            if opened:
                for step_id in opened:
                    await self.open_next(case_id, step_id, case["facts"])
                    if not await self.reviewed(case_id, step_id):  # a skipped step is reviewed too (D87)
                        return "blocked"
                continue
            if len(steps) == len(self.steps) and all(_finished(s) for s in steps.values()):
                return await self.close_case(case_id)
            return "blocked" if seen["open_exceptions"] else "waiting"

    async def open_next(self, case_id: str, step_id: str, facts: dict[str, Any]) -> None:
        """Open a step whose dependencies are met; skip it when its ``skip_when`` holds on the case facts."""
        step = await self.open_r2r_step(case_id, step_id)
        clauses = self.steps[step_id].get("skip_when", {}).get("all", [])
        holds = bool(clauses)
        for clause in clauses:
            value: Any = {"case": facts}
            for part in clause["fact"].split("."):
                value = value[part]
            holds = holds and clause["op"] == "eq" and value == clause["value"]
        if holds:
            skip = self.skip_without_grni if step_id == "accruals_adjustments" else self.skip_when_single_entity
            answer = await skip(case_id, step)
            assert "error" not in answer, answer
