"""RA-5b (XAIOS-223, Epic XAIOS-202): publication of the signed-off report on the CFO's authority and the period
lock by the controller.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
Steps 1 to 14 run once through the real path (9 and 10 skipped); each test works on its own copy of that data.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.erp.mock.read_tools import (
    disclosure_content_hash,
    statements_content_hash,
)
from aios.adapters.erp.mock.write_framework import IntegrityRejected
from aios.adapters.erp.mock.writes_r2r import R2rErpWriter
from aios.common.ids import canonical_json
from fake_agent import TENANT
from r2r_agent import ENTITY, PERIOD, R2R_SIGNOFF, R2rAgent

pytestmark = pytest.mark.xdist_group("r2r_publish_and_lock")

Audited = tuple[Path, str, dict[str, str]]


@pytest.fixture(scope="module")
def audited(tmp_path_factory: pytest.TempPathFactory) -> Audited:
    """The data directory of a case at the end of step 14, its case id and the ids the steps produced."""
    agent = R2rAgent(tmp_path_factory.mktemp("r2r_publish"))
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    done = agent.run(lambda a: a.close_through_audit_package(case_id))
    return agent.data_root, case_id, done


def _copy(data_root: Path, target: Path) -> R2rAgent:
    target.mkdir()
    agent = R2rAgent(target)
    agent.trace_tools = True
    shutil.copytree(data_root, agent.data_root, dirs_exist_ok=True)
    return agent


def _sql(agent: R2rAgent, statement: str, *values: Any) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")) as con, con:
        return con.execute(statement, values).fetchall()


def _checks(simulated: dict[str, Any]) -> dict[str, bool]:
    return {entry["id"]: entry["passed"] for entry in simulated["invariant_results"]}


async def _reports(a: R2rAgent) -> list[dict[str, Any]]:
    return (await a.ok("erp", "search_documents", {"doc_type": "financial_report", "filters": {}}))["documents"]


async def _period_status(a: R2rAgent) -> str:
    query = {"period": PERIOD, "entity_id": ENTITY}
    return (await a.ok("erp", "get_period", query))["periods"][0]["status"]


def _change_a_signed_figure(agent: R2rAgent, signoff_id: str) -> list[tuple[str, tuple[Any, ...]]]:
    """Change one figure of the signed statements and make the records' own hashes agree with it again, so that only
    the hash of the sign-off shows the change. Returns the statements that restore the data."""
    ((version_id, package_id),) = _sql(
        agent, "SELECT statements_version_id, disclosure_package_id FROM statements_signoffs WHERE id = ?", signoff_id)
    ((period, entity, comparison, text, tie_outs, variances, explanations, version_hash),) = _sql(
        agent, "SELECT period, entity_id, comparison_period, statements, tie_outs, material_variances, "
        "variance_explanations, content_hash FROM statements_versions WHERE id = ?", version_id)
    ((schedules, narrative, refs, open_items, package_hash),) = _sql(
        agent, "SELECT schedules, narrative_sections, refs, open_items, content_hash FROM disclosure_packages "
        "WHERE id = ?", package_id)
    statements = json.loads(text)  # statement name -> lines
    line = next(iter(statements.values()))[0]
    figure = next(key for key, value in line.items() if isinstance(value, (int, float)))
    line[figure] += 1
    new_version_hash = statements_content_hash({
        "period": period, "entity_id": entity, "comparison_period": comparison, "statements": statements,
        "tie_outs": json.loads(tie_outs), "material_variances": json.loads(variances),
        "variance_explanations": json.loads(explanations)})
    new_package_hash = disclosure_content_hash({
        "statements_version_id": version_id, "statements_content_hash": new_version_hash, "period": period,
        "entity_id": entity, "schedules": json.loads(schedules), "narrative_sections": json.loads(narrative),
        "references": json.loads(refs), "open_items": json.loads(open_items)})
    write_version = "UPDATE statements_versions SET statements = ?, content_hash = ? WHERE id = ?"
    write_package = "UPDATE disclosure_packages SET content_hash = ? WHERE id = ?"
    _sql(agent, write_version, canonical_json(statements), new_version_hash, version_id)
    _sql(agent, write_package, new_package_hash, package_id)
    return [(write_version, (text, version_hash, version_id)), (write_package, (package_hash, package_id))]


def _publish_directly(agent: R2rAgent, case_id: str, done: dict[str, str], audience: str, key: str) -> None:
    """The publication write of the ERP interface itself, on the CFO's authority, without the gateway's checks."""
    ((content_hash,),) = _sql(agent, "SELECT content_hash FROM statements_signoffs WHERE id = ?", done["signoff_id"])
    with agent.in_context():
        MockGatewayErp().execute(
            "publish_financial_report",
            {"signoff_id": done["signoff_id"], "audit_package_id": done["package_id"], "audience": audience},
            {"content_hash": content_hash, "authorized_by": "human:cfo", "authorized_role": "cfo"},
            case_id=case_id, idempotency_key=key)


def test_unknown_signoff_is_rejected_without_verification_failed(audited: Audited, tmp_path: Path) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")
    signoff_id, package_id = done["signoff_id"], done["package_id"]

    async def simulate(a: R2rAgent) -> list[dict[str, Any]]:
        step = await a.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)
        missing = await a.simulate_publish(case_id, step, "SO-NONE", package_id)
        _sql(a, "UPDATE statements_signoffs SET status = 'revoked' WHERE id = ?", signoff_id)
        return [missing, await a.simulate_publish(case_id, step, signoff_id, package_id)]

    for refused in agent.run(simulate):
        assert refused["state"] == "rejected" and not _checks(refused)["nothing_posted_since_signoff"], refused
        assert "exception_type" not in refused, refused


def test_erp_refuses_publication_to_a_foreign_audience_or_with_incomplete_evidence(
    audited: Audited, tmp_path: Path
) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")

    with pytest.raises(IntegrityRejected, match="report audiences"):
        _publish_directly(agent, case_id, done, "everyone", "foreign-audience")

    ((text,),) = _sql(agent, "SELECT evidence_index FROM audit_packages WHERE id = ?", done["package_id"])
    index = canonical_json({**json.loads(text), "evidence_completeness_pct": "90"})
    _sql(agent, "UPDATE audit_packages SET evidence_index = ?, index_hash = ? WHERE id = ?",
         index, hashlib.sha256(index.encode("utf-8")).hexdigest(), done["package_id"])
    with pytest.raises(IntegrityRejected, match="completeness"):
        _publish_directly(agent, case_id, done, "management", "incomplete-evidence")

    assert _sql(agent, "SELECT id FROM financial_reports WHERE status = 'published'") == []


def test_audit_package_of_a_published_report_is_not_discarded(audited: Audited, tmp_path: Path) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")
    _publish_directly(agent, case_id, done, "management", "publish-direct")

    with agent.in_context(), pytest.raises(IntegrityRejected, match="published report"):
        R2rErpWriter().discard_audit_package("discard-published", package_id=done["package_id"])

    assert _sql(agent, "SELECT status FROM audit_packages WHERE id = ?", done["package_id"]) == [("active",)]


def test_publish_requires_cfo_and_published_content_equals_signed_content(audited: Audited, tmp_path: Path) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")
    signoff_id, package_id = done["signoff_id"], done["package_id"]
    set_status = "UPDATE statements_signoffs SET status = ? WHERE id = ?"

    async def submit(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)
        missing = await a.simulate_publish(case_id, step, "SO-NONE", package_id)
        _sql(a, set_status, "revoked", signoff_id)
        revoked = await a.simulate_publish(case_id, step, signoff_id, package_id)
        _sql(a, set_status, "active", signoff_id)
        restore = _change_a_signed_figure(a, signoff_id)
        changed = await a.simulate_publish(case_id, step, signoff_id, package_id)
        for statement, values in restore:
            _sql(a, statement, *values)
        submitted = await a.publish_submit(case_id, step, signoff_id, package_id)
        early = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        return {**submitted, "refused": [missing, revoked, changed], "early": early,
                "approval": await a.approval_of(case_id), "reports": await _reports(a)}

    first = agent.run(submit)
    for refused in first["refused"]:
        assert refused["state"] == "rejected" and not _checks(refused)["signed_version"], refused
    assert first["approval"]["approver_role"] == "cfo"
    assert first["early"]["state"] == "pending_approval" and first["reports"] == []

    # A decision of someone else stays on the approval item, so it is tried on a copy of the waiting request.
    other = _copy(agent.data_root, tmp_path / "other")
    other.approve(first["approval"]["id"], "human:controller")

    async def not_the_cfo(a: R2rAgent) -> dict[str, Any]:
        answer = await a.execute_as(R2R_SIGNOFF, first["action_id"])
        return {"answer": answer, "reports": await _reports(a)}

    wrong = other.run(not_the_cfo)
    assert wrong["answer"]["state"] == "pending_approval" and wrong["reports"] == [], wrong["answer"]

    agent.approve(first["approval"]["id"], "human:cfo")

    async def publish(a: R2rAgent) -> dict[str, Any]:
        await a.signoff_resume(case_id, first, "financial_reporting")
        executed = await a.execute_as(R2R_SIGNOFF, first["action_id"])
        signoff = (await a.ok("erp", "get_document", {"doc_type": "statements_signoff",
                                                       "doc_id": signoff_id}))["document"]
        return {"executed": executed, "signoff": signoff, "reports": await _reports(a)}

    published = agent.run(publish)
    assert published["executed"].get("state") == "verified", published["executed"]
    (report,) = published["reports"]
    assert report["id"] == published["executed"]["erp_refs"]["document_id"] and report["status"] == "published"
    assert report["content_hash"] == published["signoff"]["content_hash"]
    assert (report["authorized_by"], report["authorized_role"]) == ("human:cfo", "cfo")


def test_period_lock_requires_controller_and_locks_the_period(audited: Audited, tmp_path: Path) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")
    run_id, signoff_id = done["run_id"], done["signoff_id"]

    async def publish_submit(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)
        submitted = await a.publish_submit(case_id, step, signoff_id, done["package_id"])
        return {**submitted, "approval": await a.approval_of(case_id)}

    publication = agent.run(publish_submit)
    agent.approve(publication["approval"]["id"], "human:cfo")

    async def lock_submit(a: R2rAgent) -> dict[str, Any]:
        step = await a.signoff_resume(case_id, publication, "financial_reporting")
        published = await a.execute_as(R2R_SIGNOFF, publication["action_id"])
        assert published.get("state") == "verified", published
        with a.in_context(), pytest.raises(IntegrityRejected, match="published report"):
            R2rErpWriter().revoke_statements_signoff("revoke-published", signoff_id=signoff_id)
        kept = _sql(a, "SELECT s.status, p.status FROM statements_signoffs s JOIN audit_packages p "
                       "ON p.signoff_id = s.id WHERE s.id = ?", signoff_id)
        submitted = await a.lock_submit(case_id, step, run_id)
        early = await a.execute_as(R2R_SIGNOFF, submitted["action_id"])
        return {**submitted, "kept": kept, "early": early, "approval": await a.approval_of(case_id),
                "period": await _period_status(a), "report_id": published["erp_refs"]["document_id"]}

    lock = agent.run(lock_submit)
    assert lock["kept"] == [("active", "active")]
    assert lock["approval"]["approver_role"] == "controller"
    assert lock["early"]["state"] == "pending_approval" and lock["period"] == "closing"

    other = _copy(agent.data_root, tmp_path / "other")
    other.approve(lock["approval"]["id"], "human:cfo")

    async def not_the_controller(a: R2rAgent) -> tuple[dict[str, Any], str]:
        return await a.execute_as(R2R_SIGNOFF, lock["action_id"]), await _period_status(a)

    answer, period = other.run(not_the_controller)
    assert answer["state"] == "pending_approval" and period == "closing", answer

    agent.approve(lock["approval"]["id"], "human:controller")

    async def locked(a: R2rAgent) -> dict[str, Any]:
        step = await a.signoff_resume(case_id, lock, "financial_reporting")
        executed = await a.execute_as(R2R_SIGNOFF, lock["action_id"])
        assert executed.get("state") == "verified", executed
        finished = await a.reporting_finish(case_id, step, lock["report_id"])
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {**finished, "facts": case["case"]["facts"]}

    end = agent.run(locked)
    covered = [p["status"] for p in end["periods"] if p["entity_id"] in end["report"]["entities"]]
    assert covered == ["locked"] and end["report"]["entities"] == [ENTITY]
    assert end["facts"]["report"]["period_locked"] is True
    assert end["step"]["status"] == "done" and end["evidence"]["complete"] is True, end["evidence"]


def test_posting_after_signoff_refuses_publication_and_keeps_period_unlocked(
    audited: Audited, tmp_path: Path
) -> None:
    data_root, case_id, done = audited
    agent = _copy(data_root, tmp_path / "main")
    run_id, signoff_id, package_id = done["run_id"], done["signoff_id"], done["package_id"]

    async def submit(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "financial_reporting", R2R_SIGNOFF)
        submitted = await a.publish_submit(case_id, step, signoff_id, package_id)
        return {**submitted, "approval": await a.approval_of(case_id)}

    first = agent.run(submit)
    agent.approve(first["approval"]["id"], "human:cfo")

    # A balanced entry arrives in an earlier period after the approval (D60).
    entry = "LATE-" + hashlib.sha256(case_id.encode()).hexdigest()[:8]
    for debit, credit in ((1000, 0), (0, 1000)):
        _sql(agent, "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id, "
             "entity_id) VALUES (?, NULL, '2026-09', '1101', ?, ?, ?, ?)", entry, debit, credit, entry, ENTITY)

    async def late(a: R2rAgent) -> dict[str, Any]:
        step = await a.signoff_resume(case_id, first, "financial_reporting")
        executed = await a.execute_as(R2R_SIGNOFF, first["action_id"])
        assert executed.get("error", {}).get("code") == "EXPIRED", executed
        again = await a.simulate_publish(case_id, step, signoff_id, package_id)
        assert again["state"] == "rejected" and not _checks(again)["nothing_posted_since_signoff"], again
        assert again.get("exception_type") == "verification_failed", again
        await a.write("tracker", "create_item", R2R_SIGNOFF, type="exception", case_id=case_id,
                      fields={"exception_type": again["exception_type"], "step_id": "financial_reporting"},
                      idempotency_key=f"{case_id}:late-posting")
        lock = await a.simulate_lock(case_id, step, run_id)
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {"lock": lock, "exceptions": case["open_exceptions"],
                "reports": await _reports(a), "period": await _period_status(a)}

    seen = agent.run(late)
    assert [e["exception_type"] for e in seen["exceptions"]] == ["verification_failed"]
    assert seen["lock"]["state"] == "rejected" and not _checks(seen["lock"])["nothing_posted_since_signoff"]
    assert seen["reports"] == [] and seen["period"] == "closing"
