"""RA-4b (XAIOS-222, Epic XAIOS-202): every figure of the disclosure package is a reference to the books, and the
package is not prepared without the controller.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
Steps 1 to 11 run through the real path once (9 and 10 skipped); each test works on its own copy of the data.
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fake_agent import TENANT
from r2r_agent import (
    DISCLOSURE_SCHEDULES,
    ENTITY,
    PERIOD,
    R2R_REPORTING,
    R2rAgent,
    disclosure_sections,
)

pytestmark = pytest.mark.xdist_group("r2r_disclosure")


def _copy(source: R2rAgent, tmp_path: Path) -> R2rAgent:
    """An agent on a copy of ``source``'s data (ERP, tracker, gateway and evidence)."""
    tmp_path.mkdir(exist_ok=True)
    agent = R2rAgent(tmp_path)
    agent.trace_tools = True
    shutil.copytree(source.data_root, agent.data_root, dirs_exist_ok=True)
    return agent


@pytest.fixture(scope="module")
def closed(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = R2rAgent(tmp_path_factory.mktemp("disclosure"))
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    _, version_id = agent.run(lambda a: a.close_through_statements(case_id))
    return {"agent": agent, "case_id": case_id, "version_id": version_id}


async def _packages(a: R2rAgent) -> list[dict[str, Any]]:
    query = {"doc_type": "disclosure_package", "filters": {}}
    return (await a.ok("erp", "search_documents", query))["documents"]


def _failed(simulated: dict[str, Any]) -> tuple[str, list[str]]:
    return simulated["state"], [r["id"] for r in simulated["invariant_results"] if not r["passed"]]


def test_disclosure_figures_are_ledger_references_and_typed_amounts_are_refused(
    closed: dict[str, Any], tmp_path: Path
) -> None:
    agent = _copy(closed["agent"], tmp_path / "main")
    case_id, version_id = closed["case_id"], closed["version_id"]
    complete = disclosure_sections(version_id)

    async def refused(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "disclosure_preparation", R2R_REPORTING)
        typed = [*complete, {"title": "營收", "text": "本期營收為 105,000 元。"}]
        unresolved = [*complete, {"title": "其他", "text": f"存貨為 {{{{ref:{version_id}:balance_sheet.nope}}}}。"}]
        fewer = tuple(name for name in DISCLOSURE_SCHEDULES if name != "payables_aging")
        return {"step": step,
                "typed": await a.simulate_disclosure(case_id, step, version_id, typed),
                "unresolved": await a.simulate_disclosure(case_id, step, version_id, unresolved),
                "fewer": await a.simulate_disclosure(
                    case_id, step, version_id, disclosure_sections(version_id, fewer), fewer),
                "packages": await _packages(a)}

    done = agent.run(refused)
    assert _failed(done["typed"]) == ("rejected", ["no_typed_figures"])
    assert _failed(done["unresolved"]) == ("rejected", ["figures_are_references"])
    assert _failed(done["fewer"]) == ("rejected", ["required_schedules"])
    assert done["packages"] == []

    # A balanced entry in the earlier period, on a copy of the books.
    changed = _copy(agent, tmp_path / "changed")
    with closing(sqlite3.connect(changed.data_root / TENANT / "erp.sqlite")) as con, con:
        for account, debit, credit in (("1101", 1000, 0), ("3350", 0, 1000)):
            con.execute(
                "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id, entity_id) "
                "VALUES ('LATE-1', NULL, '2026-09', ?, ?, ?, 'LATE-1', ?)", (account, debit, credit, ENTITY))

    async def late(a: R2rAgent) -> dict[str, Any]:
        simulated = await a.simulate_disclosure(case_id, done["step"], version_id, complete)
        return {"simulated": simulated, "packages": await _packages(a)}

    after = changed.run(late)
    state, failed = _failed(after["simulated"])
    assert state == "rejected" and "cross_document_consistent" in failed, after["simulated"]["invariant_results"]
    assert after["packages"] == []

    async def prepare(a: R2rAgent) -> dict[str, Any]:
        # The step is already claimed above.
        submitted = await a.gateway_submit(
            case_id, done["step"], "disclosure_package.prepare",
            {"statements_version_id": version_id, "schedule_ids": list(DISCLOSURE_SCHEDULES),
             "narrative_sections": complete}, "Every figure is a reference.", R2R_REPORTING)
        assert submitted["submitted"]["state"] == "pending_approval", submitted["submitted"]
        finished = await a.disclosure_finish(
            case_id, {**submitted, "step_item": done["step"], "action_id": submitted["simulated"]["action_id"]})
        query = {"period": PERIOD, "entity_id": ENTITY}
        return {**finished,
                "version": await a.ok("erp", "get_financial_statements", {"version_id": version_id}),
                "balances": {account: (await a.ok("erp", "get_account_balance", {"account_id": account, **query}))
                             ["balance"] for account in ("1180", "1191", "1600", "2171")},
                "sales": (await a.ok("erp", "get_gl_entries", {"period": PERIOD, "account_id": "4101"}))["entries"],
                "case": (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]}

    result = agent.run(prepare)
    assert result["executed"]["state"] == "verified"
    package = result["package"]
    statements = {r["key"]: r["value"] for r in result["version"]["references"]}
    revenue = sum(e["credit"] - e["debit"] for e in result["sales"])
    expected = {
        "income_statement.revenue": statements["income_statement.revenue"],
        "balance_sheet.fixed_assets_net": statements["balance_sheet.fixed_assets_net"],
        "schedules.receivables_aging.total": result["balances"]["1191"],
        "schedules.payables_aging.total": result["balances"]["2171"],
        "schedules.fixed_asset_movement.cost_ending": result["balances"]["1600"],
        "schedules.related_party_balances_and_transactions.receivable_ending": result["balances"]["1180"],
        "schedules.revenue_by_product.total": revenue,
    }
    assert {r["ref"]: r["value"] for r in package["refs"]} == {f"{version_id}:{k}": v for k, v in expected.items()}
    [row] = [s for s in package["schedules"] if s["schedule"] == "revenue_by_product"]
    assert row["lines"] == [{"line": "total", "value": 105000}] and revenue == 105000
    assert row["notes"] == ["無產品維度"]
    assert result["case"]["facts"]["disclosure"]["open_items"] == 1


def test_disclosure_package_always_requires_controller_approval(closed: dict[str, Any], tmp_path: Path) -> None:
    agent = _copy(closed["agent"], tmp_path / "main")
    case_id, version_id = closed["case_id"], closed["version_id"]

    async def submit(a: R2rAgent) -> dict[str, Any]:
        submitted = await a.disclosure_submit(case_id, version_id)
        early = await a.execute_as(R2R_REPORTING, submitted["action_id"])
        return {**submitted, "early": early, "approval": await a.approval_of(case_id), "packages": await _packages(a)}

    submitted = agent.run(submit)
    assert submitted["submitted"]["state"] == "pending_approval"
    assert submitted["approval"]["approver_role"] == "controller"
    assert submitted["early"]["state"] == "pending_approval" and submitted["packages"] == []

    # A decision of someone else stays on the approval item, so it is tried on a copy of the waiting request.
    other = _copy(agent, tmp_path / "other")
    other.approve(submitted["approval"]["id"], "human:sales.mgr")

    async def not_the_controller(a: R2rAgent) -> dict[str, Any]:
        answer = await a.execute_as(R2R_REPORTING, submitted["action_id"])
        return {"answer": answer, "approval": await a.approval_of(case_id), "packages": await _packages(a)}

    wrong = other.run(not_the_controller)
    assert wrong["answer"]["state"] == "pending_approval" and wrong["packages"] == [], wrong["answer"]
    assert wrong["approval"]["invalid_decision"]["reason"] == "missing_approver_role"

    done = agent.run(lambda a: a.disclosure_finish(case_id, submitted))
    assert done["executed"]["state"] == "verified"
    assert done["step"]["status"] == "done" and done["evidence"]["complete"] is True, done["evidence"]

    async def read_back(a: R2rAgent) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]["facts"], await _packages(a)

    facts, packages = agent.run(read_back)
    assert facts["disclosure"]["package_id"] == done["package"]["id"] == packages[0]["id"] and len(packages) == 1
    assert facts["disclosure"]["figures_tied"] is True
