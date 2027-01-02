"""RA-5a-2 (XAIOS-253, Epic XAIOS-202): the gateway's audit evidence package of steps 1 to 13.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
Steps 1 to 13 run through the real path (9 and 10 skipped); every call leaves its spool line as the runtime hooks
do, and nothing ingests the run before the first simulation of the package. XAIOS-323 adds that the sign-off row
needs the gateway action that wrote it. The exception is the completeness test: the test process itself sets its step 2
done without an action, which the tracker server refuses since D63 (``data_collection_without_action``).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.common.ids import canonical_json
from aios.evidence import chain
from aios.gateway.store import DB_NAME
from fake_agent import TENANT
from r2r_agent import ENTITY, PERIOD, VERIFIER, R2rAgent

pytestmark = pytest.mark.xdist_group("r2r_audit_package")

_STEPS = [
    "source_transactions", "data_collection", "journal_preparation", "accounting_rule_validation",
    "subledger_processing", "gl_posting", "account_reconciliation", "accruals_adjustments",
    "intercompany_reconciliation", "consolidation", "financial_statements", "disclosure_preparation",
    "review_approval",
]
_SKIPPED = ["intercompany_reconciliation", "consolidation"]


def _sql(agent: R2rAgent, statement: str, *values: Any) -> None:
    with closing(sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")) as con, con:
        con.execute(statement, values)


def _closed(tmp_path: Path, *, certify_data: bool) -> tuple[R2rAgent, str, dict[str, str]]:
    """A case at the end of step 13 whose tool calls are spooled and not ingested."""
    agent = R2rAgent(tmp_path)
    agent.trace_tools = True
    agent.read_evidence = False
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    done = agent.run(lambda a: a.close_through_signoff(case_id, certify_data=certify_data))
    with agent.in_context():
        assert chain.read(case_id, kinds=["tool_call"]) == []
    assert list((agent.data_root / TENANT / "spool").glob("*.jsonl"))
    return agent, case_id, done


async def _documents(a: R2rAgent, doc_type: str) -> list[dict[str, Any]]:
    return (await a.ok("erp", "search_documents", {"doc_type": doc_type, "filters": {}}))["documents"]


def _checks(simulated: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in simulated["invariant_results"]}


def _failed(simulated: dict[str, Any]) -> list[str]:
    return [entry["id"] for entry in simulated["invariant_results"] if not entry["passed"]]


def _move_signoff_action(agent: R2rAgent, case_id: str, other_case_id: str) -> None:
    """Make the verified sign-off action one of another case: its stored record and a copy of its evidence."""
    with closing(sqlite3.connect(agent.data_root / TENANT / "gateway" / DB_NAME)) as con, con:
        (record,) = [
            record for (text,) in con.execute("SELECT record FROM action_requests WHERE state = 'verified'")
            if (record := json.loads(text))["action_type"] == "financial_statements.sign_off"
        ]
        con.execute("UPDATE action_requests SET record = ? WHERE action_id = ?",
                    (canonical_json({**record, "case_id": other_case_id}), record["action_id"]))
    with agent.in_context():
        for entry in chain.read(case_id):
            if entry.get("action_id") == record["action_id"]:
                chain.append(other_case_id, entry["kind"], entry["actor"], entry["summary"], chain.full_data(entry),
                             entry.get("step_id"), record["action_id"])
        assert chain.verify(other_case_id).ok


def test_audit_package_indexes_the_evidence_of_steps_1_to_13(tmp_path: Path) -> None:
    agent, case_id, done = _closed(tmp_path, certify_data=True)
    run_id, signoff_id = done["run_id"], done["signoff_id"]
    status = "UPDATE statements_signoffs SET status = ? WHERE id = ?"

    async def body(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "audit_evidence")
        _sql(a, status, "revoked", signoff_id)
        unsigned = await a.simulate_audit_package(case_id, step, run_id)
        _sql(a, status, "active", signoff_id)

        async def review(verdict: str) -> None:
            await a.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="gl_posting",
                          verdict=verdict, findings=[f"posting batch: {verdict}"])

        await review("fail")
        incomplete = await a.simulate_audit_package(case_id, step, run_id)
        await review("pass")
        assembled = await a.audit_package(case_id, step, run_id)
        return {
            "unsigned": unsigned, "incomplete": incomplete, "assembled": assembled,
            "posted": await a.journals(status="posted"),
            "certificates": await _documents(a, "reconciliation_certificate"),
            "packages": await _documents(a, "audit_package"),
        }

    seen = agent.run(body)

    unsigned = seen["unsigned"]
    assert unsigned["state"] == "rejected" and not _checks(unsigned)["signed_off"]["passed"], unsigned

    incomplete = seen["incomplete"]
    assert incomplete["state"] == "simulated" and incomplete["approval_required"] is True, incomplete
    assert Decimal(incomplete["derived"]["evidence_completeness_pct"]) == Decimal("92.30")

    assembled = seen["assembled"]
    simulated = assembled["simulated"]
    assert Decimal(simulated["derived"]["evidence_completeness_pct"]) == 100, simulated
    assert simulated["approval_required"] is False
    assert assembled["executed"]["state"] == "verified" and assembled["step"]["status"] == "done"

    package = assembled["package"]
    index = package["evidence_index"]
    assert [p["id"] for p in seen["packages"]] == [package["id"]] and package["status"] == "active"
    assert [s["step_id"] for s in index["steps"]] == _STEPS
    assert [s["step_id"] for s in index["steps"] if s["status"] == "skipped"] == _SKIPPED
    assert all(s["complete"] and s["evidence"] for s in index["steps"])
    assert seen["posted"] and {j["id"] for j in index["journals"]} == {j["id"] for j in seen["posted"]}
    assert all(j["trail"] and None not in j["trail"].values() for j in index["journals"])
    assert {d["id"] for d in index["reconciliations"]} == {d["id"] for d in seen["certificates"]}
    assert index["signoff"]["id"] == signoff_id
    assert any(x.get("decided_by") == "human:controller" and x["step_id"] == "review_approval" for x in index["approvals"])
    assert [b["entity_id"] for b in index["trial_balances"]] == [ENTITY] and index["period"] == PERIOD
    digest = hashlib.sha256(canonical_json(index).encode("utf-8")).hexdigest()
    assert package["index_hash"] == digest == simulated["derived"]["index_hash"]


def test_audit_package_exposes_untraced_journals_and_steps_without_actions(tmp_path: Path) -> None:
    agent, case_id, done = _closed(tmp_path, certify_data=False)
    run_id = done["run_id"]

    async def body(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "audit_evidence")
        first = await a.simulate_audit_package(case_id, step, run_id)
        record = (await a.ok("gateway", "get_action", {"action_id": first["action_id"]}))["action"]
        # No action of its own; it borrows the accrual's id and the posted batch's id to look like a traced journal.
        _sql(a, "INSERT INTO journals (id, case_id, close_run_id, entity_id, period, lines, amount_twd, status, "
             "reverses_journal_id, batch_id) VALUES ('JV-UNTRACED', NULL, ?, ?, ?, '[]', 100, 'posted', "
             "(SELECT id FROM journals WHERE adjustment_type IS NOT NULL AND status = 'posted'), "
             "(SELECT batch_id FROM journals WHERE batch_id IS NOT NULL LIMIT 1))", run_id, ENTITY, PERIOD)
        second = await a.simulate_audit_package(case_id, step, run_id)
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {"first": first, "gate": record["gate"], "second": second, "open_approvals": case["open_approvals"],
                "packages": await _documents(a, "audit_package")}

    seen = agent.run(body)

    first = seen["first"]
    assert first["state"] == "simulated" and first["approval_required"] is True, first
    assert seen["gate"]["approver_role"] == "controller"
    assert Decimal(first["derived"]["evidence_completeness_pct"]) == Decimal("92.30")
    assert first["derived"]["journals_without_trail"] == 0
    assert "step data_collection: no verified action of close_data.certify" in _checks(first)["index_by_gateway"]["detail"]

    second = seen["second"]
    assert second["state"] == "rejected", second
    trail = _checks(second)["journals_have_trail"]
    assert trail["passed"] is False and "JV-UNTRACED" in trail["detail"]
    assert second["derived"]["journals_without_trail"] == 1
    assert seen["open_approvals"] == [] and seen["packages"] == []


def test_audit_package_needs_the_signoff_action_behind_the_signoff_row(tmp_path: Path) -> None:
    agent, case_id, done = _closed(tmp_path, certify_data=True)
    run_id, signoff_id = done["run_id"], done["signoff_id"]
    status = "UPDATE statements_signoffs SET status = ? WHERE id = ?"

    def sign_directly() -> None:
        """An active row of this case that no action wrote: a copy of the real one under another id."""
        with closing(sqlite3.connect(agent.data_root / TENANT / "erp.sqlite")) as con, con:
            con.execute(status, ("revoked", signoff_id))
            con.execute("CREATE TEMP TABLE copied AS SELECT * FROM statements_signoffs WHERE id = ?", (signoff_id,))
            con.execute("UPDATE copied SET id = 'SIGN-DIRECT', status = 'active'")
            con.execute("INSERT INTO statements_signoffs SELECT * FROM copied")

    async def body(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "audit_evidence")
        sign_directly()
        direct = await a.simulate_audit_package(case_id, step, run_id)
        _sql(a, status, "revoked", "SIGN-DIRECT")
        _sql(a, status, "active", signoff_id)
        written = await a.simulate_audit_package(case_id, step, run_id)
        _move_signoff_action(a, case_id, "CASE-OTHER")
        borrowed = await a.simulate_audit_package(case_id, step, run_id)
        return {"direct": direct, "written": written, "borrowed": borrowed,
                "packages": await _documents(a, "audit_package")}

    seen = agent.run(body)

    assert seen["direct"]["state"] == "rejected" and _failed(seen["direct"]) == ["signed_off"], seen["direct"]
    assert "SIGN-DIRECT" in _checks(seen["direct"])["signed_off"]["detail"]
    assert seen["written"]["state"] == "simulated" and _checks(seen["written"])["signed_off"]["passed"], seen["written"]
    # The row of this case, written by a verified action of another case with its evidence on that case's chain.
    assert seen["borrowed"]["state"] == "rejected" and _failed(seen["borrowed"]) == ["signed_off"], seen["borrowed"]
    assert seen["packages"] == []
