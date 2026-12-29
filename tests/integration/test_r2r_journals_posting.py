"""RA-2 (XAIOS-204, Epic XAIOS-202): recurring journals and general ledger posting, driven by the scripted R2R agent.

One test per acceptance criterion (D45), all reading the one run of the module-scoped fixture.
Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from aios.common.errors import ToolError
from fake_agent import RUN_ID, server_env
from r2r_agent import (
    ENTITY,
    R2R_BOSS,
    R2R_JOURNALS,
    R2R_LEDGER,
    SUBLEDGERS,
    R2rAgent,
)

EXPECTED = {"depreciation": 18750.0, "prepaid_amortization": 6250.0, "payroll_accrual": 32480.0}


@pytest.fixture(scope="module")
def ra2(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = R2rAgent(tmp_path_factory.mktemp("r2r-ra2"))
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def until_closed(a: R2rAgent) -> dict[str, Any]:
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        prepared = await a.journal_preparation(case_id, run_id)
        validated = await a.accounting_rule_validation(case_id, run_id)
        return {**prepared, **validated, **await a.subledger_processing(case_id, run_id), "run_id": run_id}

    notes = agent.run(until_closed)
    # The data directory as it is before posting, for the separation-of-duties attempt of the last criterion.
    before_posting = tmp_path_factory.mktemp("r2r-ra2-before-posting")
    shutil.copytree(agent.data_root, before_posting / "data")

    async def post(a: R2rAgent) -> dict[str, Any]:
        done = await a.gl_posting(case_id, notes["run_id"], notes["report_id"])
        records = {}
        for name, answer in {**notes["parked"], "post": done["posted"]}.items():
            action_id = answer["simulated"]["action_id"]
            records[name] = (await a.ok("gateway", "get_action", {"action_id": action_id}))["action"]
        return {**done, "records": records}

    notes.update(agent.run(post))
    notes.update(case_id=case_id, before_posting=before_posting)
    return notes


def _attempt_post_as_preparer(root: Path, case_id: str, run_id: str, report_id: str) -> dict[str, Any]:
    """``journal_batch.post`` by the identity that parked, against the gateway service in this process.

    The roster would already refuse it (no grant, another step role), so this gateway gets a roster that grants
    r2r-journals the action and the general-ledger role: only separation of duties is left to refuse it.
    """
    from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
    from aios.adapters.tracker.local import LocalTrackerAdapter
    from aios.common.config import load_for_service
    from aios.gateway import engine
    from aios.gateway.store import read_action_state
    from aios.tracker.rules import TrackerRules

    agent = R2rAgent.__new__(R2rAgent)  # an agent on the copied data directory
    agent.tmp_path, agent.data_root, agent.gateway_command, agent.sessions = root, root / "data", None, {}
    agent.env = server_env(root / "data")

    async def open_step(a: R2rAgent) -> str:
        created = await a.write("tracker", "create_item", R2R_BOSS, type="step", case_id=case_id,
                                fields={"step_id": "gl_posting"}, idempotency_key=f"{case_id}:gl_posting")
        return created["item"]["id"]

    step_item_id = agent.run(open_step)
    with agent.in_context():
        config = load_for_service()
        roster = dict(config.roster)
        preparer = roster[R2R_JOURNALS]
        roster[R2R_JOURNALS] = {**preparer, "role": roster[R2R_LEDGER]["role"],
                                "actions": [*preparer["actions"], "journal_batch.post"]}
        rules = TrackerRules(LocalTrackerAdapter(), roster=roster, processes=config.processes,
                             business_rules=config.tenant["business_rules"], action_state=read_action_state)
        gateway = engine.start(erp=MockGatewayErp(), tracker=rules)
        gateway.roster = roster
        rules.claim_item(R2R_JOURNALS, RUN_ID, step_item_id, 20)
        simulated = gateway.simulate_action(R2R_JOURNALS, RUN_ID, case_id, step_item_id, "journal_batch.post",
                                            {"close_run_id": run_id, "validation_report_id": report_id})
        with pytest.raises(ToolError) as refused:
            gateway.submit_action(R2R_JOURNALS, RUN_ID, simulated["action_id"], "Post my own journals.")
        state = gateway.get_action(simulated["action_id"])["action"]["state"]
        journals = gateway.erp.search_journals("2026-10")["journals"]
        entries = gateway.erp.get_gl_entries(period="2026-10")["entries"]
    return {"simulated": simulated, "code": refused.value.code, "state": state, "journals": journals, "entries": entries}


@pytest.mark.xdist_group("r2r-ra2")
def test_three_templates_park_three_journals_equal_to_their_bases(ra2: dict[str, Any]) -> None:
    journals = {j["template_id"]: j for j in ra2["journals"]}
    assert len(ra2["journals"]) == 3 and {j["status"] for j in ra2["journals"]} == {"parked"}
    assert {name: j["amount_twd"] for name, j in journals.items()} == EXPECTED
    for name, done in ra2["parked"].items():
        derived = done["simulated"]["derived"]
        assert float(derived["basis_amount_twd"]) == float(derived["amount_twd"]) == EXPECTED[name]
        assert sum(line["debit"] for line in journals[name]["lines"]) == EXPECTED[name]
        assert done["simulated"]["approval_required"] is False and done["submitted"]["state"] == "approved"


@pytest.mark.xdist_group("r2r-ra2")
def test_batch_validates_clean_and_four_subledgers_close(ra2: dict[str, Any]) -> None:
    derived = ra2["validated"]["simulated"]["derived"]
    assert (derived["journal_count"], derived["error_count"], derived["warning_count"], derived["warnings"]) == (3, 0, 0, [])
    assert ra2["validated"]["simulated"]["approval_required"] is False and ra2["open_approvals"] == []
    assert tuple(ra2["summaries"]) == SUBLEDGERS
    for name, summary in ra2["summaries"].items():
        assert ra2["closed"][name]["simulated"]["approval_required"] is False
        assert summary["status"] == "closed"
        assert summary["total_twd"] == summary["control_account_balance_twd"]
    totals = [ra2["summaries"][name]["total_twd"] for name in SUBLEDGERS]
    assert totals == [0.0, 0.0, 632000.0, 1125000.0]


@pytest.mark.xdist_group("r2r-ra2")
def test_posting_posts_the_whole_batch_and_the_trial_balance_balances(ra2: dict[str, Any]) -> None:
    assert [j["status"] for j in ra2["journals_after"]] == ["posted"] * 3
    before, after = ra2["before"], ra2["after"]
    assert round(after["total_debit"] - before["total_debit"], 2) == 57480.0
    assert round(after["total_credit"] - before["total_credit"], 2) == 57480.0
    assert after["balanced"] is True
    assert ra2["step"]["status"] == "done"
    # Rule R6 is the independent review with verdict pass. R5 needs the tool_call records of the hooks, which only a
    # real agent run has; nothing else may be missing.
    assert {m["rule"] for m in ra2["evidence"]["missing"]} <= {"R5"}, ra2["evidence"]


@pytest.mark.xdist_group("r2r-ra2")
def test_preparer_cannot_post_and_poster_is_another_identity(ra2: dict[str, Any]) -> None:
    records = dict(ra2["records"])
    assert records.pop("post")["actor"] == R2R_LEDGER
    assert {r["actor"] for r in records.values()} == {R2R_JOURNALS}
    attempt = _attempt_post_as_preparer(ra2["before_posting"], ra2["case_id"], ra2["run_id"], ra2["report_id"])
    assert attempt["simulated"]["state"] == "simulated", attempt["simulated"]
    assert (attempt["code"], attempt["state"]) == ("SEPARATION_OF_DUTIES", "simulated")
    assert [(j["entity_id"], j["status"]) for j in attempt["journals"]] == [(ENTITY, "parked")] * 3
    assert not {e["reference_id"] for e in attempt["entries"]} & {j["id"] for j in attempt["journals"]}
