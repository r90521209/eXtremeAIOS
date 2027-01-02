"""RA-3 (XAIOS-205, Epic XAIOS-202): account reconciliation and the GRNI accrual, driven by the scripted R2R agent.

One test per acceptance criterion (D45), all reading the one run of the module-scoped fixture.
Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from typing import Any

import pytest
from r2r_agent import CONTROLLER, ENTITY, NEXT_PERIOD, R2R_JOURNALS, R2rAgent

ACCOUNTS = {"1101", "1191", "1210", "1600", "2171", "2179", "2130", "1215"}  # 1215 since D76 (XAIOS-274)


@pytest.fixture(scope="module")
def ra3(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = R2rAgent(tmp_path_factory.mktemp("r2r-ra3"))
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def run(a: R2rAgent) -> dict[str, Any]:
        # The common precondition: steps 1 to 6 done the normal way.
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validated = await a.accounting_rule_validation(case_id, run_id)
        await a.subledger_processing(case_id, run_id)
        await a.gl_posting(case_id, run_id, validated["report_id"])

        recon = await a.account_reconciliation(case_id, run_id)
        accrual = await a.accruals_adjustments(case_id, run_id)

        action_id = accrual["simulated"]["action_id"]
        reversal_entries: list[dict[str, Any]] = []
        for journal in accrual["after"]["next_journals"]:
            found = await a.ok("erp", "get_gl_entries", {"reference_id": journal["id"]})
            reversal_entries += found["entries"]
        records, chain = await a.evidence(case_id)
        return {
            "recon": recon, "accrual": accrual,
            "action": await a.ok("gateway", "get_action", {"action_id": action_id}),
            "next_entries": (await a.ok("erp", "get_gl_entries", {"period": NEXT_PERIOD}))["entries"],
            "reversal_entries": reversal_entries, "records": records, "chain": chain,
        }

    return agent.run(run)


def _ledger_balance(trial_balance: dict[str, Any], account_id: str) -> float:
    return next(line["balance"] for line in trial_balance["lines"] if line["account_id"] == account_id)


@pytest.mark.xdist_group("r2r-ra3")
def test_the_eight_listed_accounts_reconcile_without_an_unexplained_difference(ra3: dict[str, Any]) -> None:
    recon = ra3["recon"]
    certificates = recon["certificates"]
    assert len(certificates) == 8 and set(certificates) == ACCOUNTS
    assert {(c["account_id"], c["entity_id"], c["status"]) for c in certificates.values()} == {
        (account, ENTITY, "active") for account in ACCOUNTS}
    assert {a: c["unexplained_difference_twd"] for a, c in certificates.items()} == dict.fromkeys(ACCOUNTS, 0)
    # All approved by policy, without an approval item.
    for done in recon["certified"].values():
        assert done["simulated"]["approval_required"] is False and done["submitted"]["state"] == "approved"
    assert recon["open_approvals"] == []
    assert [r["data"]["untrusted"]["decision"] for r in ra3["records"] if r["kind"] == "approval"
            and r["data"]["untrusted"].get("action_type") == "account_reconciliation.certify"] == ["auto_by_policy"] * 8
    assert certificates["1101"]["supporting_balance_twd"] == 1981100
    assert certificates["2179"]["reconciling_items"] == ["CB-2610-GRNI"]
    assert certificates["2179"]["reconciling_items_twd"] == -41000
    assert certificates["2130"]["supporting_balance_twd"] == 0
    # 1215 is explained by its open item before the accrual, and equals the basis after it (D76).
    assert certificates["1215"]["reconciling_items"] == ["CB-2610-GRNI-1215"]
    assert certificates["1215"]["reconciling_items_twd"] == -41000
    accrual = ra3["accrual"]
    assert _ledger_balance(accrual["after"]["trial_balance"], "1215") == accrual["basis"]["amount_twd"] == 41000


@pytest.mark.xdist_group("r2r-ra3")
def test_the_approved_accrual_books_the_basis_amount_and_parks_its_reversal(ra3: dict[str, Any]) -> None:
    accrual = ra3["accrual"]
    assert accrual["executed"]["state"] == "verified"
    basis = accrual["basis"]
    assert basis["amount_twd"] == 41000
    assert sum(line["qty"] * line["unit_price_twd"] for line in basis["lines"]) == 41000

    after = accrual["after"]
    [journal] = [j for j in after["journals"] if j["id"] == accrual["executed"]["erp_refs"]["document_id"]]
    assert (journal["status"], journal["entity_id"], journal["amount_twd"]) == ("posted", ENTITY, 41000)
    entries = [e for e in after["entries"] if e["reference_id"] == journal["id"]]
    assert sorted((e["account_id"], e["debit"], e["credit"]) for e in entries) == [
        ("1215", 41000, 0), ("2179", 0, 41000)]
    assert after["trial_balance"]["balanced"] is True
    assert after["trial_balance"]["total_debit"] == after["trial_balance"]["total_credit"]
    assert _ledger_balance(accrual["before"]["trial_balance"], "1210") == 632000
    assert _ledger_balance(after["trial_balance"], "1210") == 632000

    assert journal["auto_reversal_date"] == "2026-11-01"
    [reversal] = after["next_journals"]
    assert (reversal["status"], reversal["period"], reversal["reverses_journal_id"]) == (
        "parked", "2026-11", journal["id"])
    assert sorted((line["account_id"], line["debit"], line["credit"]) for line in reversal["lines"]) == [
        ("1215", 0, 41000), ("2179", 41000, 0)]
    assert ra3["reversal_entries"] == [] and ra3["next_entries"] == []


@pytest.mark.xdist_group("r2r-ra3")
def test_nothing_is_booked_before_the_controller_approves(ra3: dict[str, Any]) -> None:
    accrual = ra3["accrual"]
    assert accrual["submitted"]["state"] == "pending_approval"
    assert accrual["approval"]["approver_role"] == "controller" and accrual["approval"]["status"] == "pending"
    # The execute before the decision stops at pending_approval and writes nothing.
    assert accrual["early"]["state"] == "pending_approval" and accrual["early"]["erp_refs"] == {}, accrual["early"]

    before, pending = accrual["before"], accrual["pending"]
    assert pending["journals"] == before["journals"] and pending["next_journals"] == []
    assert not [j for j in pending["journals"] if j["adjustment_type"] is not None]
    assert pending["entries"] == before["entries"]
    assert pending["trial_balance"] == before["trial_balance"]

    # Released once, from pending_approval, and the only decision on record is the controller's.
    moves = [(h["from_state"], h["to_state"]) for h in ra3["action"]["history"]]
    assert [m for m in moves if m[1] == "approved"] == [("pending_approval", "approved")]
    assert ra3["action"]["action"]["actor"] == R2R_JOURNALS
    decisions = [
        r["data"]["untrusted"] for r in ra3["records"]
        if r["kind"] == "approval" and r["data"]["untrusted"].get("action_type") == "adjusting_journal.post"
        and "decided_by" in r["data"]["untrusted"]
    ]
    assert [(d["decision"], d["decided_by"], d["decider_role"]) for d in decisions] == [
        ("approved", CONTROLLER, "controller")]
    assert ra3["chain"]["ok"] is True
