"""XAIOS-360 (D87): step 8 is skipped when the period has no goods received but not invoiced, as the ERP says.

Two tests (D45), one per acceptance criterion. Real MCP server subprocesses, temporary data directories, no fixed ports.
Steps 1 to 7 run through the real path; the ERP data of each case is changed as test setup.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from fake_agent import TENANT
from r2r_agent import ENTITY, GRNI, PERIOD, R2R_RECONCILIATION, R2R_SIGNOFF, R2rAgent
from test_r2r_statements import _failed

STEP_8 = "accruals_adjustments"
STEPS_1_TO_7 = ("source_transactions", "data_collection", "journal_preparation", "accounting_rule_validation",
                "subledger_processing", "gl_posting", "account_reconciliation")
SKIPPED_9_10 = ("intercompany_reconciliation", "consolidation")
DONE_11_12 = ("financial_statements", "disclosure_preparation")


def _agent(tmp_path: Path) -> tuple[R2rAgent, str]:
    agent = R2rAgent(tmp_path)
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    return agent, agent.open_close_command()


def _change_erp(agent: R2rAgent, *statements: str) -> list[int]:
    """Test setup, not an action: change the temporary ERP; the rows each statement touched."""
    with closing(sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")) as con:
        changed = [con.execute(statement).rowcount for statement in statements]
        con.commit()
    return changed


async def _through_reconciliation(a: R2rAgent, case_id: str) -> str:
    """Steps 1 to 7; the close run id."""
    run_id = (await a.source_transactions(case_id))["run_id"]
    await a.data_collection(case_id, run_id)
    await a.journal_preparation(case_id, run_id)
    validated = await a.accounting_rule_validation(case_id, run_id)
    await a.subledger_processing(case_id, run_id)
    await a.gl_posting(case_id, run_id, validated["report_id"])
    await a.account_reconciliation(case_id, run_id)
    return run_id


_BASIS = f"WHERE basis_type = '{GRNI}' AND period = '{PERIOD}' AND entity_id = '{ENTITY}'"


def test_ac1_a_month_without_grni_skips_step_8_and_can_be_signed_off(tmp_path: Path) -> None:
    agent, case_id = _agent(tmp_path)
    assert _change_erp(agent, f"UPDATE calculation_bases SET amount_twd = 0 {_BASIS}",
                       "DELETE FROM open_items WHERE source_document_id = 'CB-2610-GRNI'") == [1, 2]

    async def scenario(a: R2rAgent) -> dict[str, Any]:
        run_id = await _through_reconciliation(a, case_id)
        recorded = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]["facts"]["recon"]
        answer = await a.skip_without_grni(case_id, await a.open_r2r_step(case_id, STEP_8))
        assert "error" not in answer, answer
        verdict = await a.verify_step(case_id, STEP_8)
        for skipped in SKIPPED_9_10:
            answer = await a.skip_when_single_entity(case_id, await a.open_r2r_step(case_id, skipped))
            assert "error" not in answer, answer
        statements = await a.financial_statements(case_id, run_id)
        version_id = statements["version"]["statements"]["version_id"]
        package = await a.disclosure_finish(case_id, await a.disclosure_submit(case_id, version_id))
        step = await a.r2r_step(case_id, "review_approval", R2R_SIGNOFF)
        signoff = await a.write(
            "gateway", "simulate_action", R2R_SIGNOFF, case_id=case_id, step_item_id=step["id"],
            action_type="financial_statements.sign_off",
            payload={"statements_version_id": version_id, "disclosure_package_id": package["package"]["id"]})
        return {"recorded": recorded, "verdict": verdict, "signoff": signoff,
                "step": await a.step_of(case_id, STEP_8),
                "statuses": {s: (await a.step_of(case_id, s))["status"]
                             for s in (*STEPS_1_TO_7, *SKIPPED_9_10, *DONE_11_12)},
                "journals": await a.journals(limit=100) + (await a.ok(
                    "erp", "search_journals", {"period": a.next_period, "limit": 100}))["journals"],
                "evidence": await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": STEP_8})}

    done = agent.run(scenario)
    assert done["recorded"]["grni_basis_twd"] == 0 and done["recorded"]["unexplained_difference_twd"] == 0
    assert done["verdict"] == "pass"
    assert (done["step"]["status"], done["step"]["outcome"]) == ("cancelled", "skipped")
    assert done["statuses"] == {**dict.fromkeys(STEPS_1_TO_7 + DONE_11_12, "done"),
                                **dict.fromkeys(SKIPPED_9_10, "cancelled")}
    assert 0 < len(done["journals"]) < 100 and [j for j in done["journals"] if j["adjustment_type"]] == []
    assert done["evidence"]["complete"] is True, done["evidence"]
    assert _failed(done["signoff"]) == ("simulated", [])


def test_ac2_step_8_is_not_skipped_when_the_erp_has_grni_or_no_basis(tmp_path: Path) -> None:
    agent, case_id = _agent(tmp_path)

    async def scenario(a: R2rAgent) -> dict[str, Any]:
        run_id = await _through_reconciliation(a, case_id)
        case = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await a.write("tracker", "patch_case_facts", R2R_RECONCILIATION, case_id=case_id,
                      patch={"recon": {"grni_basis_twd": 0}}, expected_version=case["version"])
        step = await a.open_r2r_step(case_id, STEP_8)
        scope = {"close_run_id": run_id, "case_id": case_id}

        async def attempt() -> dict[str, Any]:
            return {"erp": (await a.ok("erp", "get_entities", scope))["grni_basis_twd"],
                    "answer": await a.skip_without_grni(case_id, step, decide=False),
                    "status": (await a.step_of(case_id, STEP_8))["status"]}

        with_basis = await attempt()
        assert _change_erp(a, f"DELETE FROM calculation_bases {_BASIS}") == [1]
        return {"recorded": case["facts"]["recon"]["grni_basis_twd"], "with_basis": with_basis,
                "without_row": await attempt()}

    done = agent.run(scenario)
    for attempted, erp in ((done["with_basis"], 41000), (done["without_row"], None)):
        assert attempted["answer"].get("error", {}).get("code") == "INVALID_TRANSITION", attempted["answer"]
        assert attempted["status"] == "ready"
        assert attempted["erp"] == erp
    assert done["recorded"] == 41000  # what step 7 recorded before it was overwritten
