"""Well-behaved fake agent, inquiry to sales order (XAIOS-67, T08-1).

A scripted agent following the step protocol drives a small order (1000 pcs P-CN-0401 for C-1001, contract
skipped) through real MCP server subprocesses only. One test per acceptance criterion (D45); AC1 to AC3 read
the one scripted run of the module-scoped fixture, AC4 runs a second case with a bigger discount.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fake_agent import PRODUCT, FakeAgent, Run


def _run(tmp_path: Path, script: str) -> Run:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.create_case(script)
    return agent.run(lambda a: getattr(a, script)(case_id))


@pytest.fixture(scope="module")
def main_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    return _run(tmp_path_factory.mktemp("fake-agent-main"), "main_case")


def kinds(records: list[dict[str, Any]], step_id: str) -> set[str]:
    return {record["kind"] for record in records if record.get("step_id") == step_id}


@pytest.mark.xdist_group("fake-agent-main")
def test_ac1_discount_beyond_authority_waits_for_approval(main_run: Run) -> None:
    pending, approved = main_run.notes["pending"], main_run.notes["approved"]
    assert pending["simulated"]["approval_required"] is True
    assert pending["submitted"]["state"] == "pending_approval"
    assert pending["step_status"] == "awaiting_approval" and pending["approver_role"] == "sales_manager"
    assert pending["early"]["state"] == "pending_approval" and pending["early"]["erp_refs"] == {}
    assert pending["quotations_before"] == []
    assert approved["executed"]["state"] == "verified"
    quotation = approved["quotation"]
    assert quotation["status"] == "issued"
    assert [(line["product_id"], line["qty"], line["unit_price"]) for line in quotation["lines"]] == [(PRODUCT, 1000, 10.2)]
    assert float(approved["derived"]["discount_pct"]) == 15.0 and float(approved["derived"]["amount_twd"]) == 10200.0


@pytest.mark.xdist_group("fake-agent-main")
def test_ac2_acceptance_skips_the_contract_and_creates_the_order(main_run: Run) -> None:
    final = main_run.notes["final"]
    steps = final["steps"]
    assert final["waiting_status"] == "waiting" and final["waiting_wake_on"] == ["customer.accepted_quote"]
    assert steps["quote"]["status"] == "done" and steps["order"]["status"] == "done"
    assert steps["contract"]["status"] == "cancelled" and steps["contract"]["outcome"] == "skipped"
    assert final["quotation"]["status"] == "accepted"
    order = final["order"]
    assert order["credit_status"] == "credit_hold" and len(final["orders"]) == 1
    assert order["source_document_id"] == final["quotation"]["id"]
    assert order["lines"] == final["quotation"]["lines"] and order["payment_terms"] == final["quotation"]["payment_terms"]
    assert float(final["order_action"]["simulated"]["derived"]["amount_twd"]) == 10200.0


@pytest.mark.xdist_group("fake-agent-main")
def test_ac3_every_step_has_its_evidence_and_the_chain_holds(main_run: Run) -> None:
    final = main_run.notes["final"]
    records = final["records"]
    assert final["chain"]["ok"] is True
    for step_id in ("quote", "order"):
        assert {"decision", "simulation", "policy_evaluation", "approval", "execution", "verification"} <= kinds(records, step_id)
        assert any(r["kind"] == "decision" and r["actor"]["id"] == "o2c-sales" for r in records if r.get("step_id") == step_id)
    assert [r["kind"] for r in records].count("external_input") == 1
    assert not any(r["kind"] == "guard_denial" for r in records)


def test_ac4_the_wrong_approver_role_does_not_unlock_the_action(tmp_path: Path) -> None:
    notes = _run(tmp_path, "variant_case").notes
    assert notes["approver_role"] == "finance_manager"
    # The spec text says NOT_APPROVED; the services answer pending_approval: the tracker reads a decision by a
    # decider without the role as still pending (and records the guard_denial), so the gateway never gets to
    # refuse it. Either way nothing is executed. See the XAIOS-67 ticket comment on the AC4 wording.
    assert "error" not in notes["refused"]
    assert notes["refused"]["state"] == "pending_approval" and notes["refused"]["erp_refs"] == {}
    assert notes["quotations"] == []
    denials = [r for r in notes["records"] if r["kind"] == "guard_denial"]
    assert denials and denials[0]["data"]["untrusted"]["code"] == "INVALID_DECISION"
    assert notes["chain"]["ok"] is True
