"""XAIOS-256: the close of the next period posts the reversal of the earlier accrual.

One test per acceptance criterion (D45). Real MCP server subprocesses, a temporary data directory, no fixed ports.
2026-10 is closed and locked through the normal actions, then the close of 2026-11 runs once; the second test goes on
with the same case from step 8.
"""

from __future__ import annotations

from typing import Any

import pytest
from r2r_agent import CONTROLLER, ENTITY, PERIOD, R2R_SIGNOFF, R2rAgent

pytestmark = pytest.mark.xdist_group("r2r_period_reversal")

NEXT = "2026-11"


async def _close_and_lock(a: R2rAgent, case_id: str) -> None:
    """Steps 1 to 15 of the first period: the controller and, for the publication, the CFO approve."""
    done = await a.close_through_audit_package(case_id)
    step = await a.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)

    async def approved(submitted: dict[str, Any], decider: str) -> dict[str, Any]:
        a.approve((await a.approval_of(case_id))["id"], decider)
        await a.signoff_resume(case_id, submitted, step_id="financial_reporting")
        executed = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        assert executed.get("state") == "verified", executed
        return executed

    publish = await a.publish_submit(case_id, step, done["signoff_id"], done["package_id"])
    published = await approved(publish, "human:cfo")
    await approved(await a.lock_submit(case_id, step, done["run_id"]), CONTROLLER)
    await a.reporting_finish(case_id, step, published["erp_refs"]["document_id"])


async def _ledger(a: R2rAgent, journal_id: str) -> list[tuple[str, str, float, float]]:
    entries = (await a.ok("erp", "get_gl_entries", {"reference_id": journal_id}))["entries"]
    return sorted((e["period"], e["account_id"], e["debit"], e["credit"]) for e in entries)


@pytest.fixture(scope="module")
def november(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The case of 2026-11 at the end of step 7, and what the ERP held on the way."""
    agent = R2rAgent(tmp_path_factory.mktemp("r2r_period_reversal"))
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    october = agent.open_close_command()
    agent.run(lambda a: _close_and_lock(a, october))
    agent.advance_clock(28)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-14
    agent.period = NEXT
    agent.seed_period()
    case_id = agent.open_close_command()

    async def to_reconciliation(a: R2rAgent) -> dict[str, Any]:
        (reversal,) = await a.journals(status="parked")
        locked = (await a.ok("erp", "get_period", {"period": PERIOD, "entity_id": ENTITY}))["periods"][0]["status"]
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validation = await a.accounting_rule_validation(case_id, run_id)
        await a.subledger_processing(case_id, run_id)
        posting = await a.gl_posting(case_id, run_id, validation["report_id"])
        reconciliation = await a.account_reconciliation(case_id, run_id)
        report = (await a.ok("erp", "get_document", {
            "doc_type": "validation_report", "doc_id": validation["report_id"]}))["document"]
        return {"reversal": reversal, "locked": locked, "run_id": run_id, "validation": validation,
                "report": report, "posting": posting, "reconciliation": reconciliation,
                "posted": await a.journals(status="posted"), "entries": await _ledger(a, reversal["id"]),
                "balances": await a.balances(NEXT)}

    return {"agent": agent, "case_id": case_id, **agent.run(to_reconciliation)}


def test_ac1_next_close_posts_the_parked_reversal(november: dict[str, Any]) -> None:
    reversal = november["reversal"]
    assert november["locked"] == "locked"
    assert reversal["status"] == "parked" and reversal["reverses_journal_id"] and reversal["amount_twd"] == 41000
    assert reversal["id"] in {entry["journal_id"] for entry in november["report"]["journals"]}

    posted = november["posting"]["posted"]
    assert posted["submitted"]["state"] == "pending_approval", posted["submitted"]
    assert posted["early"]["state"] == "pending_approval" and posted["early"]["erp_refs"] == {}, posted["early"]
    assert november["validation"]["validated"]["submitted"]["state"] == "pending_approval"

    batch_id = posted["executed"]["erp_refs"]["document_id"]
    (journal,) = [j for j in november["posted"] if j["id"] == reversal["id"]]
    assert journal["batch_id"] == batch_id and journal["close_run_id"] != november["run_id"]
    assert november["entries"] == [(NEXT, "1215", 0.0, 41000.0), (NEXT, "2179", 41000.0, 0.0)]

    assert {a: november["reconciliation"]["balances"][a]["balance"] for a in ("1210", "2179")} == {
        "1210": 632000, "2179": 0}
    assert november["balances"].get("1215", 0) == 0 and november["balances"].get("2179", 0) == 0
    assert november["reconciliation"]["certificates"]["2179"]["reconciling_items"] == ["CB-2611-GRNI"]
    assert {c["unexplained_difference_twd"] for c in november["reconciliation"]["certificates"].values()} == {0}


def test_ac2_posted_reversal_has_an_evidence_trail(november: dict[str, Any]) -> None:
    agent, case_id, run_id = november["agent"], november["case_id"], november["run_id"]

    async def to_audit_package(a: R2rAgent) -> dict[str, Any]:
        accrual = await a.accruals_adjustments(case_id, run_id)
        for skipped in ("intercompany_reconciliation", "consolidation"):
            await a.skip_when_single_entity(case_id, await a.open_r2r_step(case_id, skipped))
        statements = await a.financial_statements(case_id, run_id)
        version_id = statements["version"]["statements"]["version_id"]
        package = await a.disclosure_finish(case_id, await a.disclosure_submit(case_id, version_id))
        submitted = await a.signoff_submit(case_id, version_id, package["package"]["id"])
        a.approve((await a.approval_of(case_id))["id"], CONTROLLER)
        step = await a.signoff_resume(case_id, submitted)
        executed = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        assert executed.get("state") == "verified", executed
        await a.signoff_finish(case_id, step, executed["erp_refs"]["document_id"])
        audit = await a.r2r_step(case_id, "audit_evidence")
        return {"accrual": accrual, "simulated": await a.simulate_audit_package(case_id, audit, run_id)}

    done = agent.run(to_audit_package)

    assert done["accrual"]["executed"]["state"] == "verified"
    assert done["accrual"]["basis"]["amount_twd"] == 20500
    simulated = done["simulated"]
    checks = {entry["id"]: entry for entry in simulated["invariant_results"]}
    assert simulated["derived"]["journals_without_trail"] == 0, checks
    assert checks["journals_have_trail"]["passed"] is True and simulated["state"] == "simulated", checks
