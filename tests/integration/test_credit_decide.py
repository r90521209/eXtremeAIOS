"""credit.decide (XAIOS-143, D2-1): policy-routed credit check of the order, driven by the scripted fake agent.

One test per acceptance criterion (D45). AC2 to AC4 read the one S04 run of the module-scoped fixture.
Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fake_agent import FakeAgent

S04_QTY, S04_PRICE = 10000, 10.5


def _agent(tmp_path: Path, customer: str, qty: int, terms: str) -> tuple[FakeAgent, str]:
    agent = FakeAgent(tmp_path).for_customer(customer, qty, terms)
    agent.reset_erp()
    return agent, agent.create_case(f"credit check {customer}")


def test_credit_normal_customer_auto_released(tmp_path: Path) -> None:
    agent, case_id = _agent(tmp_path, "C-1001", 10000, "eom30")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, 10.5)
        before = await a.order_of(order_id)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        executed = await a.credit_execute(credit["action_id"])
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {"before": before, "credit": credit, "executed": executed, "order": await a.order_of(order_id),
                "approvals": case["open_approvals"]}

    out = agent.run(script)
    assert out["before"]["credit_status"] == "credit_hold"
    assert out["credit"]["simulated"]["approval_required"] is False and out["credit"]["submitted"]["state"] == "approved"
    assert out["approvals"] == []
    assert out["executed"]["state"] == "verified"
    assert out["order"]["credit_status"] == "released"


@pytest.fixture(scope="module")
def s04(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent, case_id = _agent(tmp_path_factory.mktemp("credit-s04"), "C-1002", S04_QTY, "net30")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, S04_PRICE)
        credit = await a.credit_submit(case_id, order_id, "release_over_limit",
                                       "Customer is overdue and over the limit; asking the credit manager.")
        approval = await a.approval_of(case_id)
        early = await a.credit_execute(credit["action_id"])
        notes: dict[str, Any] = {"credit": credit, "approval": approval, "early": early,
                                 "order_early": await a.order_of(order_id)}
        a.approve(approval["id"], "human:credit.mgr")
        await a.ok("gateway", "get_action", {"action_id": credit["action_id"]})
        notes["executed"] = await a.credit_execute(credit["action_id"])
        notes["order_after"] = await a.order_of(order_id)
        notes["records"], _ = await a.evidence(case_id)
        return notes

    return agent.run(script)


@pytest.mark.xdist_group("credit-s04")
def test_credit_overdue_waits_for_credit_manager(s04: dict[str, Any]) -> None:
    assert s04["credit"]["simulated"]["approval_required"] is True
    assert s04["approval"]["approver_role"] == "credit_manager"
    assert s04["early"]["state"] == "pending_approval" and s04["early"]["erp_refs"] == {}
    assert s04["order_early"]["credit_status"] == "credit_hold"


@pytest.mark.xdist_group("credit-s04")
def test_credit_manager_approval_releases_order(s04: dict[str, Any]) -> None:
    assert s04["executed"]["state"] == "verified"
    assert s04["order_after"]["credit_status"] == "released"


@pytest.mark.xdist_group("credit-s04")
def test_credit_basis_in_evidence(s04: dict[str, Any]) -> None:
    records = [r for r in s04["records"] if r.get("step_id") == "credit_check"]
    simulation = next(r for r in records if r["kind"] == "simulation")
    shown = simulation["data"]["untrusted"]["derived"]
    assert (float(shown["exposure_twd"]), float(shown["limit_twd"]), float(shown["overdue_amount_twd"])) == (585000, 500000, 120000)
    # The payload is not copied into the simulation record (only its hash): decision and rationale are in the
    # policy evaluation (decision) and in the agent's decision record (decision and rationale).
    assert "release_over_limit" in str(next(r for r in records if r["kind"] == "policy_evaluation")["data"])
    summary = str(next(r for r in records if r["kind"] == "decision"))
    assert "release_over_limit" in summary and "Customer is overdue and over the limit" in summary
