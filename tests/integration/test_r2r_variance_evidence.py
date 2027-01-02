"""XAIOS-319 (D78, D83): an explanation of a material variance cites a ledger entry behind the change of its line.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports. The
close runs once through step 8 under a copy of the configuration that compares with the prior period; both tests only
simulate step 11.
"""

from __future__ import annotations

from typing import Any

import pytest
from r2r_agent import R2R_REPORTING, R2rAgent
from test_r2r_statements import PRIOR, _failed, _prior_period_policy

pytestmark = pytest.mark.xdist_group("r2r_variance_evidence")
INVENTORY = "balance_sheet.inventory"  # account 1210: 509,000 at the end of 2026-09, 673,000 now


@pytest.fixture(scope="module")
def simulated(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The answer of one simulation per list of cited evidence, and ``silent``: the one without an explanation."""
    root = tmp_path_factory.mktemp("variance")
    agent = R2rAgent(root)
    agent.gateway_command = _prior_period_policy(root)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def scenario(a: R2rAgent) -> dict[str, Any]:
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validated = await a.accounting_rule_validation(case_id, run_id)
        await a.subledger_processing(case_id, run_id)
        await a.gl_posting(case_id, run_id, validated["report_id"])
        certificate = (await a.account_reconciliation(case_id, run_id))["certificates"]["1210"]["id"]
        basis = (await a.accruals_adjustments(case_id, run_id))["basis"]["basis_document_id"]
        for skipped in ("intercompany_reconciliation", "consolidation"):
            await a.skip_when_single_entity(case_id, await a.open_r2r_step(case_id, skipped))
        step = await a.r2r_step(case_id, "financial_statements", R2R_REPORTING)
        cited = {
            "case": [case_id],
            "run": [run_id],
            "certificate": [certificate],
            "other account": ["R2R-2610-SALE"],
            "other period": ["R2R-OPENING-E-TW01"],
            "entry": ["R2R-2610-RECEIPT"],
            "source document": ["R2R-2610-PURCHASE", case_id, basis],
        }
        answers = {"silent": await a.simulate_statements(case_id, step, run_id, PRIOR)}
        for name, evidence in cited.items():
            answers[name] = await a.simulate_statements(case_id, step, run_id, PRIOR, [
                {"line": INVENTORY, "text": "本期進貨使存貨成為 {{ref:balance_sheet.inventory}}", "evidence": evidence}])
        return answers

    return agent.run(scenario)  # type: ignore[no-any-return]


def test_evidence_that_is_not_behind_the_change_is_rejected(simulated: dict[str, Any]) -> None:
    """AC1: the close's own case, run and certificate, an entry of other accounts, and one of an earlier period."""
    for name in ("case", "run", "certificate", "other account", "other period"):
        assert _failed(simulated[name]) == ("rejected", ["explanations_cite_evidence"]), name
        detail = next(r["detail"] for r in simulated[name]["invariant_results"] if not r["passed"])
        assert "cites no ledger entry behind its change" in detail and "1210" in detail, (name, detail)


def test_an_entry_behind_the_change_or_its_source_document_explains_it(simulated: dict[str, Any]) -> None:
    """AC2: the entry itself, or its source document next to ids that do not count: the close case and the calculation
    basis of its accrual."""
    unexplained = simulated["silent"]["derived"]["unexplained_material_variances"]
    assert unexplained > 0
    for name in ("entry", "source document"):
        assert _failed(simulated[name]) == ("simulated", []), name
        assert simulated[name]["derived"]["unexplained_material_variances"] == unexplained - 1, name
