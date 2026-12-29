"""PA-1 (XAIOS-180, Epic XAIOS-179): purchase requisition and budget check, driven by the scripted P2P fake agent.

One test per acceptance criterion (D45), all reading the one P01 run of the module-scoped fixture.
Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from typing import Any

import pytest
from p2p_agent import P01_TEXT, P2pAgent


@pytest.fixture(scope="module")
def p01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    agent = P2pAgent(tmp_path_factory.mktemp("p2p-pa1"))
    agent.reset_erp()
    case_id = agent.requisition_command()

    async def script(a: P2pAgent) -> dict[str, Any]:
        notes = await a.requisition_and_budget(case_id)
        notes["case"] = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        return notes

    notes = agent.run(script)
    notes["case_id"] = case_id
    return notes


@pytest.mark.xdist_group("p2p-pa1")
def test_requisition_command_creates_p2p_case_with_external_input(p01: dict[str, Any]) -> None:
    case = p01["case"]
    assert case["process_id"] == "p2p" and case["facts"]["requisition"]["requester_id"] == "E-2001"
    assert case["facts"]["requisition"]["raw_text"] == P01_TEXT and case["facts"]["requisition"]["channel"] == "internal_form"
    inputs = [r for r in p01["records"] if r["kind"] == "external_input"]
    assert len(inputs) == 1 and p01["case_id"] == case["id"]
    shown = str(inputs[0]["data"])
    assert "requisition" in shown and "E-2001" in shown and "demo_operator" in shown


@pytest.mark.xdist_group("p2p-pa1")
def test_requisition_becomes_structured(p01: dict[str, Any]) -> None:
    requisition = p01["requisition"]
    assert requisition["lines"] == [{"material_id": "M-CU-01", "qty": 300}]
    assert requisition["needed_by"] == "2026-12-10" and requisition["cost_center"] == "CC-PRD"
    assert requisition["requester_id"] == "E-2001" and requisition["status"] == "open"
    assert float(requisition["estimated_amount_twd"]) == 124500  # 300 kg x last purchase price 415


@pytest.mark.xdist_group("p2p-pa1")
def test_budget_passes_by_policy_and_commits(p01: dict[str, Any]) -> None:
    committed = p01["committed"]
    assert committed["simulated"]["approval_required"] is False and committed["submitted"]["state"] == "approved"
    assert p01["open_approvals"] == []
    assert (p01["budget_before"]["committed_twd"], p01["budget_after"]["committed_twd"]) == (600000, 724500)
    assert p01["budget_after"]["remaining_twd"] == 1200000 - 124500


@pytest.mark.xdist_group("p2p-pa1")
def test_budget_basis_in_evidence(p01: dict[str, Any]) -> None:
    records = [r for r in p01["records"] if r.get("step_id") == "budget_check"]
    derived = next(r for r in records if r["kind"] == "simulation")["data"]["untrusted"]["derived"]
    assert (float(derived["budget_remaining_twd"]), float(derived["estimated_amount_twd"])) == (1200000, 124500)
    assert derived["requester_limit_exceeded"] is False and derived["over_budget"] is False
    policy = str(next(r for r in records if r["kind"] == "policy_evaluation")["data"])
    assert "derived.requester_limit_exceeded" in policy and "'approval_required': False" in policy
