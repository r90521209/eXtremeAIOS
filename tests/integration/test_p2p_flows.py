"""PA-7 (XAIOS-186, Epic XAIOS-179): the scripted P2P fake agent runs P01 to closed and P12 to the fraud stop.

One test per acceptance criterion (D45). Two module-scoped runs (``p2p_flows.run_p01`` and ``run_p12``) through real MCP
server subprocesses and the real dispatcher; the human only approves ``supplier_payment.authorize`` and stands in for
the supplier and the bank. Temporary data directories, no fixed ports.
"""

from __future__ import annotations

from typing import Any

import pytest
from p2p_flows import (
    FINANCE_MANAGER,
    FRAUD_ACCOUNT,
    INDEPENDENT_STEPS,
    P2P_STEPS,
    run_p01,
    run_p12,
)


@pytest.fixture(scope="module")
def p01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return run_p01(tmp_path_factory.mktemp("p2p-pa7-p01"))


@pytest.fixture(scope="module")
def p12(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return run_p12(tmp_path_factory.mktemp("p2p-pa7-p12"))


@pytest.mark.xdist_group("p2p-pa7")
def test_p01_runs_to_closed_with_one_human_approval_and_the_contract_skipped(p01: dict[str, Any]) -> None:
    assert p01["closed"]["status"] == "closed"
    steps = {sid: step["status"] for sid, step in p01["steps"].items()}
    assert steps["contract"] == "cancelled" and p01["steps"]["contract"]["outcome"] == "skipped"
    assert {sid for sid, status in steps.items() if status == "done"} == set(P2P_STEPS) - {"contract"}
    assert [a["approver_role"] for a in p01["approvals"]] == ["finance_manager"]
    approvals = [r["data"]["untrusted"] for r in p01["records"] if r["kind"] == "approval"]
    assert [(a["action_type"], a["decision"], a["decided_by"]) for a in approvals if "decided_by" in a] == [
        ("supplier_payment.authorize", "approved", FINANCE_MANAGER)]
    human = p01["human"]
    assert [h for h in human if h.startswith("approve")] == ["approve:supplier_payment.authorize"]
    assert set(human) - {"approve:supplier_payment.authorize"} == {
        "requisition", "supplier_quote:S-3001", "supplier_quote:S-3002", "supplier_quote:S-3003", "po_confirmation",
        "goods_delivery", "inspection_result", "supplier_invoice", "payment_confirmation"}
    lowest = min(p01["quotes"], key=lambda q: q["lines"][0]["qty"] * q["lines"][0]["unit_price"])
    assert len(p01["quotes"]) == 3 and p01["order"]["supplier_id"] == lowest["supplier_id"] == "S-3001"
    [invoice] = p01["invoices"]
    assert p01["payment"]["amount_twd"] == invoice["total_twd"] == 129150 and p01["payment"]["status"] == "confirmed"
    assert [i["open_twd"] for i in p01["ap_items"]] == [0]
    assert sum(e["debit"] for e in p01["gl"]) == sum(e["credit"] for e in p01["gl"]) == 129150


@pytest.mark.xdist_group("p2p-pa7")
def test_p01_every_step_has_complete_evidence_and_the_chain_verifies(p01: dict[str, Any]) -> None:
    gaps = {sid: sorted({m["rule"] for m in r["missing"]}) for sid, r in p01["complete"].items()}
    assert gaps == {sid: [] for sid in P2P_STEPS}
    reviews = {r["step_id"] for r in p01["records"] if r["kind"] == "independent_review"}
    assert set(INDEPENDENT_STEPS) <= reviews
    assert p01["chain"]["ok"] is True
    # R5 has no exemption (D69): the records of the human approval are there and matched their calls.
    written = [(r["kind"], r["data"]["untrusted"]) for r in p01["records"]]
    operations = {data.get("operation") for kind, data in written if kind == "work_item_change"}
    assert {"create_approval", "await_approval"} <= operations
    assert [data["decision"] for kind, data in written if kind == "approval" and "decided_by" in data] == ["approved"]


@pytest.mark.xdist_group("p2p-pa7")
def test_p12_opens_suspected_fraud_without_payment_and_the_vendor_master_is_unchanged(p12: dict[str, Any]) -> None:
    [exception] = p12["open_exceptions"]
    assert (exception["exception_type"], exception["status"]) == ("suspected_fraud", "open")
    assert p12["case"]["status"] != "closed"
    refused = [r["data"]["untrusted"] for r in p12["records"] if r["kind"] == "simulation"
               and r["data"]["untrusted"]["action_type"] == "supplier_invoice.register"]
    assert [r["state"] for r in refused] == ["rejected"]
    assert p12["bank_payments"] == 0
    assert p12["master"] == [("0000-1111-0001",)] and p12["master"] != [(FRAUD_ACCOUNT,)]
    assert p12["chain"]["ok"] is True
