"""RA-4a-2 (XAIOS-228, Epic XAIOS-202): the financial statements come from the ledger, tie out, and the agent cannot
leave the tenant comparison policy.

One test (D45). Real MCP server subprocesses, temporary data directories, no fixed ports. Steps 1 to 8 run through the
real path and 9 and 10 are skipped. The changed policy is read from a temporary copy of the configuration.
"""

from __future__ import annotations

import shutil
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from aios.adapters.erp.mock import db
from fake_agent import REPO
from r2r_agent import CONTROLLER, ENTITY, PERIOD, R2R_REPORTING, R2rAgent

PRIOR = "2026-09"
EVIDENCE = ["R2R-2610-RECEIPT"]  # the ledger entry of the period's goods receipt
# The gateway server reading the configuration (and so the policy) under argv[1].
LAUNCHER = """
import sys
from pathlib import Path
from aios.common import config
from aios.gateway import engine
from aios.servers import gateway
config.REPO_ROOT = engine.REPO_ROOT = Path(sys.argv[1])
gateway.main()
"""


def _failed(simulated: dict[str, Any]) -> tuple[str, list[str]]:
    return simulated["state"], [r["id"] for r in simulated["invariant_results"] if not r["passed"]]


def _prior_period_policy(tmp_path: Path) -> list[str]:
    """A copy of the configuration that compares with the prior period; returns the gateway command using it."""
    root = tmp_path / "repo"
    for name in ("config", "contracts", ".claude", "assurance"):
        shutil.copytree(REPO / name, root / name)
    shutil.copy(REPO / ".mcp.json", root)
    rules = root / "config" / "tenants" / "demo-tw-mfg" / "policy" / "business-rules.yaml"
    text = rules.read_text(encoding="utf-8")
    assert text.count("comparison: none") == 1
    rules.write_text(text.replace("comparison: none", "comparison: prior_period"), encoding="utf-8")
    launcher = tmp_path / "gateway_launcher.py"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    return [sys.executable, str(launcher), str(root)]


def test_etw01_statements_tie_out_and_revenue_equals_period_transactions(tmp_path: Path) -> None:
    agent = R2rAgent(tmp_path)
    agent.trace_tools = True  # every call leaves its tool_call line, like the runtime hook (rule R5)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def steps_one_to_ten(a: R2rAgent) -> str:
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validated = await a.accounting_rule_validation(case_id, run_id)
        await a.subledger_processing(case_id, run_id)
        await a.gl_posting(case_id, run_id, validated["report_id"])
        await a.account_reconciliation(case_id, run_id)
        await a.accruals_adjustments(case_id, run_id)
        for skipped in ("intercompany_reconciliation", "consolidation"):
            answer = await a.skip_when_single_entity(case_id, await a.open_r2r_step(case_id, skipped))
            assert "error" not in answer, answer
        return run_id

    run_id = agent.run(steps_one_to_ten)
    # The same books for the changed policy, so that its simulations leave this case's step evidence alone.
    (tmp_path / "policy").mkdir()
    other = R2rAgent(tmp_path / "policy")
    shutil.copytree(agent.data_root, other.data_root, dirs_exist_ok=True)
    other.gateway_command = _prior_period_policy(tmp_path / "policy")

    async def step_eleven(a: R2rAgent) -> dict[str, Any]:
        async def refused(step: dict[str, Any]) -> list[dict[str, Any]]:
            typed = [{"line": "balance_sheet.inventory", "text": "存貨增加 164,000 元", "evidence": EVIDENCE}]
            uncited = [{"line": "balance_sheet.inventory", "text": "本期進貨尚未耗用", "evidence": ["JV-NOPE"]}]
            return [await a.simulate_statements(case_id, step, run_id, PRIOR),
                    await a.simulate_statements(case_id, step, run_id, None, typed),
                    await a.simulate_statements(case_id, step, run_id, None, uncited)]

        done = await a.financial_statements(case_id, run_id, refused)
        return {**done,
                "case": (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"],
                "sales": (await a.ok("erp", "get_gl_entries", {"period": PERIOD, "account_id": "4101"}))["entries"],
                "cash": (await a.ok("erp", "get_gl_entries", {"period": PERIOD, "account_id": "1101"}))["entries"]}

    done = agent.run(step_eleven)

    # Verified without a person; four statements, and every number has a reference id of this version.
    assert done["executed"]["state"] == "verified" and done["simulated"]["approval_required"] is False
    version = done["version"]["statements"]
    references = {r["ref"]: r["value"] for r in done["version"]["references"]}
    figures = {}
    for name in ("balance_sheet", "income_statement", "equity_statement", "cash_flow_statement"):
        assert version[name], name
        figures.update({f"{name}.{line['line']}": line["value"] for line in version[name]})
    for tie in done["version"]["tie_outs"]:
        figures.update({f"tie_outs.{tie['id']}.{side}": tie[side] for side in ("left", "right")})
    assert references == {f"{version['version_id']}:{key}": value for key, value in figures.items()}

    # The three tie-outs pass; assets equal liabilities plus equity by the trial balance too.
    assert {t["id"]: t["passed"] for t in done["version"]["tie_outs"]} == {
        "balance_sheet": True, "net_income": True, "cash_flow": True}
    balances = {line["account_id"]: line["balance"] for line in done["trial_balance"]["lines"]}
    assets = round(sum(v for account, v in balances.items() if account[0] == "1"), 2)
    claims = round(-sum(v for account, v in balances.items() if account[0] != "1"), 2)
    assert assets == claims == figures["balance_sheet.total_assets"] == 3604000
    assert round(figures["balance_sheet.total_liabilities"] + figures["balance_sheet.total_equity"], 2) == assets

    revenue = sum(e["credit"] - e["debit"] for e in done["sales"])
    cash_change = sum(e["debit"] - e["credit"] for e in done["cash"])
    assert figures["income_statement.revenue"] == revenue == 105000
    assert figures["cash_flow_statement.net_change_in_cash"] == cash_change == -18900

    # The recorded ledger position is the ledger's now: the period, and all earlier periods together.
    with agent.in_context(), closing(db.connect_readonly()) as connection:
        now = {
            scope: tuple(connection.execute(
                f"SELECT COUNT(*), MAX(rowid) FROM gl_entries WHERE entity_id = ? AND period {operator} ?",
                (ENTITY, PERIOD)).fetchone())
            for scope, operator in (("period", "="), ("earlier", "<"))
        }
    assert {(p["entity_id"], p["scope"]): (p["entry_count"], p["max_seq"]) for p in version["gl_position"]} == {
        (ENTITY, scope): found for scope, found in now.items()}

    facts = done["case"]["facts"]["statements"]
    assert facts == {"version_id": version["version_id"], "tie_out_passed": True, "material_variances": 0}
    # Rejected simulations: first, because one that is wrongly accepted also leaves the step evidence incomplete.
    comparison, typed, uncited = done["probed"]
    assert _failed(comparison) == ("rejected", ["comparison_matches_policy"])
    assert _failed(typed) == ("rejected", ["explanations_cite_evidence"])
    assert _failed(uncited) == ("rejected", ["explanations_cite_evidence"])
    assert done["step"]["status"] == "done" and done["evidence"]["complete"] is True, done["evidence"]

    async def changed_policy(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "financial_statements", R2R_REPORTING)
        without = await a.simulate_statements(case_id, step, run_id)
        explained = await a.simulate_statements(case_id, step, run_id, PRIOR, [{
            "line": "balance_sheet.inventory", "evidence": EVIDENCE,
            "text": "本期進貨使存貨成為 {{ref:balance_sheet.inventory}}"}])
        silent = await a.simulate_statements(case_id, step, run_id, PRIOR)
        submitted = await a.write("gateway", "submit_action", R2R_REPORTING, action_id=silent["action_id"],
                                  rationale="Material changes against the prior period are not yet explained.")
        return {"without": without, "explained": explained, "silent": silent, "submitted": submitted,
                "approval": await a.approval_of(case_id)}

    changed = other.run(changed_policy)
    assert _failed(changed["without"]) == ("rejected", ["comparison_matches_policy"])
    silent = changed["silent"]["derived"]
    assert changed["silent"]["state"] == "simulated" and changed["silent"]["approval_required"] is True
    assert silent["material_variance_count"] == silent["unexplained_material_variances"] > 0
    # An explanation that cites evidence and refers to the figure is accepted and explains its line.
    assert changed["explained"]["state"] == "simulated"
    assert changed["explained"]["derived"]["unexplained_material_variances"] == silent["material_variance_count"] - 1
    assert changed["submitted"]["state"] == "pending_approval"
    assert changed["approval"]["approver_role"] == CONTROLLER.removeprefix("human:")
