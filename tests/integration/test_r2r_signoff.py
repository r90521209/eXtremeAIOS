"""RA-5 (XAIOS-207, Epic XAIOS-202): the controller signs the statements and disclosure, and the ERP records what
was signed and the ledger position it was signed at. XAIOS-323 adds that the independent review names the signed
version and that the version still follows the comparison policy.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
Steps 1 to 12 run through the real path (9 and 10 skipped).
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock.read_tools import signed_content_hash
from fake_agent import TENANT
from r2r_agent import ENTITY, PERIOD, R2R_SIGNOFF, VERIFIER, R2rAgent
from test_r2r_statements import _prior_period_policy

pytestmark = pytest.mark.xdist_group("r2r_signoff")

_LATE = "LATE-1"


def _erp(agent: R2rAgent) -> sqlite3.Connection:
    return sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")


def _ledger_position(agent: R2rAgent) -> dict[str, tuple[int, int]]:
    """Entries and highest sequence of the period and of everything before it, read from the ledger itself."""
    with closing(_erp(agent)) as con:
        return {
            scope: con.execute(
                f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM gl_entries WHERE entity_id = ? AND period {op} ?",
                (ENTITY, PERIOD)).fetchone()
            for scope, op in (("period", "="), ("earlier", "<"))
        }


async def _signoffs(a: R2rAgent) -> list[dict[str, Any]]:
    query = {"doc_type": "statements_signoff", "filters": {}}
    return (await a.ok("erp", "search_documents", query))["documents"]


def test_signoff_requires_the_controller_and_records_what_was_signed(tmp_path: Path) -> None:
    main = tmp_path / "main"
    main.mkdir()
    agent = R2rAgent(main)
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def submit(a: R2rAgent) -> dict[str, Any]:
        _, version_id = await a.close_through_statements(case_id)
        package = await a.disclosure_finish(case_id, await a.disclosure_submit(case_id, version_id))
        package_id = package["package"]["id"]
        submitted = await a.signoff_submit(case_id, version_id, package_id)
        early = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        return {**submitted, "version_id": version_id, "package_id": package_id, "early": early,
                "approval": await a.approval_of(case_id), "signoffs": await _signoffs(a)}

    first = agent.run(submit)
    assert first["approval"]["approver_role"] == "controller"
    assert first["early"]["state"] == "pending_approval" and first["signoffs"] == []

    # A decision of someone else stays on the approval item, so it is tried on a copy of the waiting request.
    (tmp_path / "other").mkdir()
    other = R2rAgent(tmp_path / "other")
    other.trace_tools = True
    shutil.copytree(agent.data_root, other.data_root, dirs_exist_ok=True)
    other.approve(first["approval"]["id"], "human:sales.mgr")

    async def not_the_controller(a: R2rAgent) -> dict[str, Any]:
        answer = await a.execute_as(R2R_SIGNOFF, first["action_id"])
        return {"answer": answer, "signoffs": await _signoffs(a)}

    wrong = other.run(not_the_controller)
    assert wrong["answer"]["state"] == "pending_approval" and wrong["signoffs"] == [], wrong["answer"]

    # After the approval a balanced entry arrives in an earlier period. It changes no figure (both lines are on the
    # same account), so only the ledger position of the statements version shows it (D60).
    agent.approve(first["approval"]["id"], "human:controller")
    with closing(_erp(agent)) as con, con:
        for debit, credit in ((1000, 0), (0, 1000)):
            con.execute(
                "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id, entity_id) "
                "VALUES (?, NULL, '2026-09', '1101', ?, ?, ?, ?)", (_LATE, debit, credit, _LATE, ENTITY))

    async def late(a: R2rAgent) -> dict[str, Any]:
        step = await a.signoff_resume(case_id, first)
        answer = await a.execute_as(R2R_SIGNOFF, first["action_id"])
        return {"step": step, "answer": answer, "signoffs": await _signoffs(a)}

    expired = agent.run(late)
    assert expired["answer"].get("error", {}).get("code") == "EXPIRED", expired["answer"]
    assert expired["signoffs"] == []

    with closing(_erp(agent)) as con, con:
        con.execute("DELETE FROM gl_entries WHERE entry_no = ?", (_LATE,))

    async def sign(a: R2rAgent) -> dict[str, Any]:
        submitted = await a.signoff_submit(case_id, first["version_id"], first["package_id"], expired["step"])
        a.approve((await a.approval_of(case_id))["id"], "human:controller")
        step = await a.signoff_resume(case_id, submitted)
        executed = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        assert executed.get("state") == "verified", executed
        finished = await a.signoff_finish(case_id, step, executed["erp_refs"]["document_id"])
        return {**finished, "signoffs": await _signoffs(a)}

    done = agent.run(sign)
    signoff = done["signoff"]
    with closing(_erp(agent)) as con:
        recomputed = signed_content_hash(con, first["version_id"], first["package_id"])
    assert signoff["content_hash"] == recomputed
    assert (signoff["signed_by"], signoff["signed_role"]) == ("human:controller", "controller")
    assert signoff["status"] == "active" and [s["id"] for s in done["signoffs"]] == [signoff["id"]]
    recorded = {row["scope"]: (row["entry_count"], row["max_seq"]) for row in signoff["gl_position"]}
    assert recorded == _ledger_position(agent)
    assert recorded["period"][0] > 0 and recorded["earlier"][0] > 0
    assert done["step"]["status"] == "done" and done["evidence"]["complete"] is True, done["evidence"]


def _ready_to_sign(tmp_path: Path) -> tuple[R2rAgent, str, dict[str, Any]]:
    """A case at the start of step 13: the statements are reviewed and the disclosure package is prepared."""
    agent = R2rAgent(tmp_path)
    agent.trace_tools = True
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def body(a: R2rAgent) -> dict[str, Any]:
        _, version_id = await a.close_through_statements(case_id)
        package = await a.disclosure_finish(case_id, await a.disclosure_submit(case_id, version_id))
        step = await a.r2r_step(case_id, "review_approval", R2R_SIGNOFF)
        return {"version_id": version_id, "package_id": package["package"]["id"], "step": step}

    return agent, case_id, agent.run(body)


async def _simulate_signoff(a: R2rAgent, case_id: str, ready: dict[str, Any]) -> dict[str, Any]:
    return await a.write(
        "gateway", "simulate_action", R2R_SIGNOFF, case_id=case_id, step_item_id=ready["step"]["id"],
        action_type="financial_statements.sign_off",
        payload={"statements_version_id": ready["version_id"], "disclosure_package_id": ready["package_id"]})


def _failures(simulated: dict[str, Any]) -> dict[str, str]:
    return {r["id"]: r["detail"] for r in simulated["invariant_results"] if not r["passed"]}


def test_signoff_requires_a_review_that_lists_the_signed_statements_version(tmp_path: Path) -> None:
    agent, case_id, ready = _ready_to_sign(tmp_path)

    async def body(a: R2rAgent) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        right = await a.statements_reviewed(case_id)
        assert right["document_id"] == ready["version_id"]
        listed: list[dict[str, Any]] = [
            {},
            {"reviewed": [{**right, "document_id": "SV-OTHER"}]},
            {"reviewed": [{**right, "content_hash": "0" * 64}]},
            {"reviewed": [right]},
        ]
        simulated = []
        for extra in listed:  # each becomes the latest review of the step
            await a.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="financial_statements",
                          verdict="pass", findings=[], **extra)
            simulated.append(await _simulate_signoff(a, case_id, ready))
        return simulated, await _signoffs(a)

    (unlisted, other_version, other_hash, listed), signoffs = agent.run(body)

    for refused in (unlisted, other_version, other_hash):
        assert refused["state"] == "rejected" and list(_failures(refused)) == ["independent_review_passed"], refused
        assert refused["derived"]["independent_review_passed"] is False
    assert listed["state"] == "simulated" and listed["derived"]["independent_review_passed"] is True, listed
    assert signoffs == []


def test_signoff_refuses_a_version_that_no_longer_follows_the_comparison_policy(tmp_path: Path) -> None:
    (tmp_path / "main").mkdir()
    agent, case_id, ready = _ready_to_sign(tmp_path / "main")
    # The same books for the changed policy.
    (tmp_path / "policy").mkdir()
    other = R2rAgent(tmp_path / "policy")
    other.trace_tools = True
    shutil.copytree(agent.data_root, other.data_root, dirs_exist_ok=True)
    other.gateway_command = _prior_period_policy(tmp_path / "policy")

    unchanged = agent.run(lambda a: _simulate_signoff(a, case_id, ready))

    async def refuse(a: R2rAgent) -> dict[str, Any]:
        query = {"version_id": ready["version_id"]}
        version = (await a.ok("erp", "get_financial_statements", query))["statements"]
        return {"version": version, "answer": await _simulate_signoff(a, case_id, ready),
                "signoffs": await _signoffs(a)}

    seen = other.run(refuse)
    changed = seen["answer"]

    assert seen["version"]["comparison_period"] is None  # generated under close.comparison: none
    assert seen["signoffs"] == []
    assert unchanged["state"] == "simulated" and _failures(unchanged) == {}, unchanged
    assert changed["state"] == "rejected" and list(_failures(changed)) == ["versions_current"], changed
    assert "close.comparison is prior_period" in _failures(changed)["versions_current"]
