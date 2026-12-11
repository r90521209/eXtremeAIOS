"""``Gateway.submit_action`` for an action that needs a person (XAIOS-117, T06-4d, gateway.md section 3 step 4).

Records come from the real ``simulate_action`` (test-double action module, FakeErp); the tracker is the
local adapter with the real ``TrackerRules`` behind the three gateway-only internals. Configuration is the
repository's; tracker, evidence and store live in ``tmp_path``.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

from typing import Any

import test_gateway_simulate as _sim
from aios.common.errors import ToolError
from aios.evidence import chain
from test_gateway_simulate import ACTION, SALES
from test_gateway_submit_action import (  # noqa: F401 - fixtures and helpers of the submit tests
    AGENT_RUN,
    RATIONALE,
    S,
    _Actions,
    _Steps,
    _tool_call,
    env,
    sub,
)

ESCALATING = {"amount_twd": _sim.BIG["amount_twd"], "discount_pct": 25, "margin_pct": 30}


def needs_person(sub: S, **derived: Any) -> str:
    """Simulate an action whose gate asks for a person; return its action id."""
    sub.double.derived = {**_sim.BIG, **derived}
    result = sub.base.simulate()
    assert result["state"] == "simulated" and result["approval_required"] is True, result
    return result["action_id"]


def approvals(sub: S) -> list[dict[str, Any]]:
    return sub.adapter.search(type="approval", case_id=sub.case_id)


def step(sub: S, step_id: str | None = None) -> dict[str, Any]:
    return sub.adapter.get(step_id or sub.step_id)


# --- the legal path -------------------------------------------------------------------------------
def test_a_single_approver_gets_one_pending_item_with_everything_needed(sub):
    action_id = needs_person(sub)
    answer = sub.submit(action_id, rationale="Customer asked; ERP doc SO-4711")
    (item,) = approvals(sub)
    assert answer == {"action_id": action_id, "state": "pending_approval", "approval_item_id": item["id"]}
    record = sub.record(action_id)
    assert item["status"] == "pending" and item["approver_role"] == "sales_manager"
    assert item["payload_hash"] == record["payload_hash"] and item["action_id"] == action_id
    assert ACTION in item["title"]
    summary = item["summary_md"]
    assert f"Action type: {ACTION}" in summary
    assert f"Case: {sub.case_id}" in summary and "Step: quote" in summary and f"Submitted by: {SALES}" in summary
    assert '"document_id": "PREVIEW"' in summary  # the effect preview
    assert "derived.amount_twd gt 1000000" in summary and "gate mode: conditional" in summary  # the trigger
    assert "> Customer asked; ERP doc SO-4711" in summary and "not verified, not trusted" in summary
    assert "customer_active: passed" in summary  # the invariants
    assert "Approve before:" in summary
    assert record["state"] == "pending_approval" and record["approval"] == {"item_id": item["id"]}
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "pending_approval")]
    held = step(sub)
    assert held["status"] == "awaiting_approval" and held["lease"] is None and held["action_ids"] == [action_id]
    assert sub.evidence("approval") == []  # a decision of a person is the only approval record
    assert len(sub.erp.previews) == 2  # simulation, and once more at submit
    assert chain.verify(sub.case_id).ok


def test_the_escalated_role_of_the_record_is_the_one_asked(sub):
    action_id = needs_person(sub, **ESCALATING)
    assert sub.record(action_id)["gate"]["approver_role"] == "finance_manager"
    sub.submit(action_id)
    (item,) = approvals(sub)
    assert item["approver_role"] == "finance_manager"
    assert item["approver_role"] != sub.gateway.approvals["gates"][ACTION]["approver_role"]


# --- tracker failures ---------------------------------------------------------------------------------


def _boom() -> None:
    raise ToolError("TRACKER_UNAVAILABLE", "down")


# --- concurrency -------------------------------------------------------------------------------------------------------
THREADS, ROUNDS = 6, 12
