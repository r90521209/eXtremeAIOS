"""RA-4a-1 (XAIOS-206, Epic XAIOS-202): steps 9 and 10 are skipped for a one-entity close, after the ERP scope check.

One test (D45). Real MCP server subprocesses, temporary data directories, no fixed ports. Steps 1 to 8 run through the
real path; nothing is patched to close them.
"""

from __future__ import annotations

from typing import Any

from r2r_agent import ENTITY, R2rAgent

SKIPPED = ("intercompany_reconciliation", "consolidation")


def test_single_entity_close_skips_intercompany_and_consolidation_after_erp_scope_check(tmp_path: Any) -> None:
    agent = R2rAgent(tmp_path)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def script(a: R2rAgent) -> dict[str, Any]:
        run_id = (await a.source_transactions(case_id))["run_id"]
        a.seed_foreign_close_run("CR-OTHER-CASE", "CASE-OTHER")  # another case's run (test setup)
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validated = await a.accounting_rule_validation(case_id, run_id)
        await a.subledger_processing(case_id, run_id)
        await a.gl_posting(case_id, run_id, validated["report_id"])
        await a.account_reconciliation(case_id, run_id)
        await a.accruals_adjustments(case_id, run_id)

        case = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        scope = {
            "all": await a.ok("erp", "get_entities", {}),
            "run": await a.ok("erp", "get_entities", {"close_run_id": run_id, "case_id": case_id}),
            "foreign": await a.call("erp", "get_entities", {"close_run_id": "CR-OTHER-CASE", "case_id": case_id}),
            "foreign_unchecked": await a.ok("erp", "get_entities", {"close_run_id": "CR-OTHER-CASE"}),
            "missing": await a.call("erp", "get_entities", {"close_run_id": "CR-NOPE", "case_id": case_id}),
        }

        # Step 9: a close run of another case, or one that does not exist, is refused; no decision record needed first.
        step9 = await a.open_r2r_step(case_id, SKIPPED[0])
        refused = {}
        for bad in ("CR-OTHER-CASE", "CR-NOPE"):
            await a.set_close_run_fact(case_id, bad)
            refused[bad] = await a.skip_when_single_entity(case_id, step9, decide=False)
        await a.set_close_run_fact(case_id, run_id)
        skipped9 = await a.skip_when_single_entity(case_id, step9)
        step10 = await a.open_r2r_step(case_id, SKIPPED[1])
        skipped10 = await a.skip_when_single_entity(case_id, step10)
        completeness = {s: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": s})
                         for s in SKIPPED}
        records, _ = await a.evidence(case_id)
        return {"case": case, "run_id": run_id, "scope": scope, "refused": refused, "skipped": (skipped9, skipped10),
                "completeness": completeness, "records": records}

    done = agent.run(script)
    case, run_id, scope = done["case"], done["run_id"], done["scope"]
    assert case["facts"]["close"]["is_group"] is False and case["facts"]["close"]["entities"] == [ENTITY]

    # The ERP: two entities overall, one in the scope of the run; another case's run, or none, is NOT_FOUND.
    assert scope["all"]["is_group"] is True and len(scope["all"]["entities"]) >= 2
    assert [e["id"] for e in scope["run"]["entities"]] == [ENTITY] and scope["run"]["is_group"] is False
    assert scope["foreign"]["error"]["code"] == "NOT_FOUND" and scope["missing"]["error"]["code"] == "NOT_FOUND"
    assert scope["foreign_unchecked"]["is_group"] is False  # the owner check is the tracker's, which always passes case_id

    # Refused when the fact points at another case's run or at none.
    for answer in done["refused"].values():
        assert answer.get("error", {}).get("code") == "INVALID_TRANSITION", answer

    # Both skips are accepted and recorded with the step cancelled and outcome skipped.
    for answer in done["skipped"]:
        assert "error" not in answer, answer
        assert answer["item"]["status"] == "cancelled" and answer["item"]["outcome"] == "skipped"

    # A decision citing the case facts is on record for each step, so neither R2 nor R7 is missing.
    for step_id in SKIPPED:
        decisions = [r for r in done["records"] if r["kind"] == "decision" and r.get("step_id") == step_id]
        assert decisions, step_id
        missing = done["completeness"][step_id]["missing"]
        # Compare the rule field only: the message holds a random record id, which can contain "R2" or "R7".
        assert not [m for m in missing if m["rule"] in ("R2", "R7")], (step_id, missing)
    assert run_id.startswith("CR-")
