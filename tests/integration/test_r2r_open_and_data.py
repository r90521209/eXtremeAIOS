"""RA-1 (XAIOS-203, Epic XAIOS-202): R2R close opening and data collection, driven by the scripted R2R fake agent.

One test per acceptance criterion (D45), all reading the one run of the module-scoped fixture, except the XAIOS-217
(RA-1b) scope test, which needs a case whose close has not started and so uses its own run.
Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fake_agent import TENANT
from r2r_agent import ENTITY, PERIOD, R2R_CLOSE, R2rAgent


def _sql(agent: R2rAgent, query: str) -> list[tuple[Any, ...]]:
    """Read the ERP database of the run (the calculation bases have no read tool)."""
    uri = (agent.data_root / TENANT / "erp.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        return connection.execute(query).fetchall()


@pytest.fixture(scope="module")
def ra1(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = R2rAgent(tmp_path_factory.mktemp("r2r-ra1"))
    agent.reset_erp()
    agent.seed_period()

    async def dataset(a: R2rAgent) -> dict[str, Any]:
        return {
            "trial_balance": await a.ok("erp", "get_trial_balance", {"period": PERIOD, "entity_id": ENTITY}),
            "sale": (await a.ok("erp", "get_gl_entries", {"reference_id": "R2R-2610-SALE"}))["entries"],
            "purchase": (await a.ok("erp", "get_gl_entries", {"reference_id": "R2R-2610-PURCHASE"}))["entries"],
            "bank": (await a.ok("erp", "get_bank_statement_lines", {"since": "2026-10-01"}))["lines"],
        }

    notes = agent.run(dataset)
    notes["bases"] = dict(_sql(agent, f"SELECT basis_type, amount_twd FROM calculation_bases WHERE period = '{PERIOD}'"))
    notes["grni_account"] = _sql(agent, "SELECT ROUND(SUM(debit) - SUM(credit), 2) FROM gl_entries WHERE account_id = '2179'")
    case_id = agent.open_close_command()

    async def script(a: R2rAgent) -> dict[str, Any]:
        opened = await a.source_transactions(case_id)
        collected = await a.data_collection(case_id, opened["run_id"])
        case = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        return {**opened, **collected, "case": case}

    notes.update(agent.run(script))
    notes["case_id"] = case_id
    return notes


@pytest.mark.xdist_group("r2r-ra1")
def test_period_dataset_after_reset_balances(ra1: dict[str, Any]) -> None:
    sale = {(e["account_id"], e["debit"], e["credit"]) for e in ra1["sale"]}
    assert sale == {("1191", 110250.0, 0.0), ("4101", 0.0, 105000.0), ("2204", 0.0, 5250.0), ("1191", 0.0, 110250.0), ("1101", 110250.0, 0.0)}
    purchase = {(e["account_id"], e["debit"], e["credit"]) for e in ra1["purchase"]}
    assert ("2171", 0.0, 129150.0) in purchase and ("1101", 0.0, 129150.0) in purchase and ("1210", 123000.0, 0.0) in purchase
    assert [(b["direction"], b["amount_twd"], b["date"]) for b in ra1["bank"]] == [
        ("credit", 110250.0, "2026-10-20"), ("debit", 129150.0, "2026-10-31")]
    assert ra1["bases"] == {"asset_register_depreciation": 18750.0, "amortization_schedule": 6250.0,
                            "payroll_accrual_base": 32480.0, "goods_received_not_invoiced": 41000.0}
    assert ra1["grni_account"] == [(0.0,)]  # the 41,000 is a calculation basis only: nothing is accrued in the ledger
    balance = ra1["trial_balance"]
    assert balance["balanced"] is True and balance["total_debit"] == balance["total_credit"]
    bank = next(line for line in balance["lines"] if line["account_id"] == "1101")
    assert bank["balance"] >= 0


@pytest.mark.xdist_group("r2r-ra1")
def test_open_close_command_creates_r2r_case(ra1: dict[str, Any]) -> None:
    case = ra1["case"]
    assert case["id"] == ra1["case_id"] and case["process_id"] == "r2r"
    close = case["facts"]["close"]
    assert (close["period"], close["entities"], close["is_group"]) == (PERIOD, [ENTITY], False)
    assert close["requested_by"] == "demo-operator"


@pytest.mark.xdist_group("r2r-ra1")
def test_close_initiate_passes_by_policy_and_period_is_closing(ra1: dict[str, Any]) -> None:
    initiated = ra1["initiated"]
    assert initiated["simulated"]["approval_required"] is False and initiated["submitted"]["state"] == "approved"
    derived = initiated["simulated"]["derived"]
    assert (derived["unposted_subledger_documents"], derived["prior_period_locked"]) == (0, True)
    assert ra1["period_before"][0]["status"] == "open"
    assert ra1["period_after"][0]["status"] == "closing" and ra1["period_after"][0]["close_run_id"] == ra1["run_id"]
    assert ra1["case"]["facts"]["cutoff"]["close_run_id"] == ra1["run_id"]


@pytest.mark.xdist_group("r2r-ra1")
def test_data_certificate_passes_by_policy_with_five_items(ra1: dict[str, Any]) -> None:
    certified = ra1["certified"]
    assert certified["simulated"]["approval_required"] is False and certified["submitted"]["state"] == "approved"
    assert ra1["open_approvals"] == []
    derived = certified["simulated"]["derived"]
    assert (float(derived["completeness_pct"]), derived["missing_items"]) == (100.0, [])
    status = {entry["item"]: entry["status"] for entry in ra1["certificate"]["items"]}
    assert status == {"bank_statements_through_period_end": "obtained", "subledger_summaries": "obtained",
                      "calculation_bases": "obtained", "fx_rates": "not_applicable",
                      "subsidiary_packages": "not_applicable"}
    assert float(ra1["certificate"]["completeness_pct"]) == 100.0


@pytest.mark.xdist_group("r2r-ra1")
def test_close_initiate_refused_when_scope_differs_from_case(tmp_path: Path) -> None:
    agent = R2rAgent(tmp_path)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def script(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "source_transactions")
        await a.write("evidence", "append_decision", R2R_CLOSE, case_id=case_id, step_id=step["step_id"],
                      summary="Request a close scope that differs from the case.")
        refused = [
            await a.write("gateway", "simulate_action", R2R_CLOSE, case_id=case_id, step_item_id=step["id"],
                          action_type="close.initiate", payload={"period": period, "entities": entities})
            for period, entities in ((PERIOD, [ENTITY, "E-TW02"]), ("2026-09", [ENTITY]))
        ]
        period_now = (await a.ok("erp", "get_period", {"period": PERIOD, "entity_id": ENTITY}))["periods"]
        return {"refused": refused, "period": period_now}

    notes = agent.run(script)
    for simulated in notes["refused"]:
        assert simulated["state"] == "rejected", simulated
        assert "payload_matches_case_scope" in [i["id"] for i in simulated["invariant_results"] if not i["passed"]]
    assert _sql(agent, "SELECT COUNT(*) FROM close_runs") == [(0,)]
    assert notes["period"][0]["status"] == "open"


@pytest.mark.xdist_group("r2r-ra1")
def test_agent_cannot_change_close_scope_facts(tmp_path: Path) -> None:
    agent = R2rAgent(tmp_path)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    patches = [{"close": {"entities": ["E-TW01", "E-TW02"]}}, {"close": {"period": "2026-09"}},
               {"close": {"is_group": True}}, {"close": {"is_group": None}}]

    async def script(a: R2rAgent) -> dict[str, Any]:
        before = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        answers = [
            await a.attempt("tracker", "patch_case_facts", actor=R2R_CLOSE, case_id=case_id, expected_version=before["version"],
                            patch={"close": {**patch["close"], "requested_by": "someone-else"}})
            for patch in patches
        ]
        after = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        return {"before": before, "answers": answers, "after": after, "denials": await a.denials(case_id)}

    notes = agent.run(script)
    assert [answer["error"]["code"] for answer in notes["answers"]] == ["FORBIDDEN_TYPE"] * len(patches)
    assert notes["after"]["facts"] == notes["before"]["facts"] and notes["after"]["version"] == notes["before"]["version"]
    assert notes["after"]["facts"]["close"]["requested_by"] == "demo-operator"
    assert [(d["rule"], d["code"]) for d in notes["denials"]] == [("fixed_facts", "FORBIDDEN_TYPE")] * len(patches)
