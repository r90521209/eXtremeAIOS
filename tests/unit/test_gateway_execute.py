"""``Gateway.execute_action`` (XAIOS-62, gateway.md section 4): one test per acceptance criterion.

Records come from the real ``simulate_action`` and ``submit_action`` (test-double action module of
``quote.issue``, FakeErp with a write); the tracker is the local adapter with the real ``TrackerRules``.
Everything lives in ``tmp_path``.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

import sys
from typing import Any

import pytest
from aios.common import clock
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway.actions import VerificationResult
from test_gateway_simulate import MODULE, SALES
from test_gateway_submit_action import AGENT_RUN, S, env, sub  # noqa: F401 - fixtures
from test_gateway_submit_action_human import needs_person

MANAGER = "human:sales.mgr"


def _install(sub: S, passed: bool = True) -> list[dict[str, Any]]:
    """ERP write and read-back doubles; returns the list of ERP writes."""
    writes: list[dict[str, Any]] = []

    def execute(erp_op: str, payload: Any, derived: Any, *, case_id: str, idempotency_key: str) -> dict[str, Any]:
        writes.append({"erp_op": erp_op, "key": idempotency_key, "case_id": case_id})
        return {"document_type": "quotation", "document_id": f"Q-{len(writes)}"}

    sub.erp.execute = execute  # type: ignore[attr-defined]
    detail = "" if passed else "lines differ"
    sys.modules[MODULE].verify = lambda payload, derived, refs, erp: VerificationResult(passed, detail)
    return writes


def _call(sub: S, action_id: str, actor: str = SALES) -> dict[str, Any]:
    return sub.gateway.execute_action(actor, AGENT_RUN, action_id)


def _decide(sub: S, payload_hash: str | None = None, by: str = MANAGER) -> None:
    """The person decides: the approval item is approved."""
    (item,) = sub.adapter.search(type="approval", case_id=sub.case_id)
    fields: dict[str, Any] = {"decided_by": by, "decided_at": clock.now().isoformat()}
    if payload_hash is not None:
        fields["payload_hash"] = payload_hash
    sub.adapter.transition(item["id"], "approved", item["version"], fields)


def _ready(sub: S) -> str:
    action_id = needs_person(sub)
    sub.submit(action_id)
    return action_id


def test_ac1_approved_action_is_executed_and_verified(sub):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    result = _call(sub, action_id)
    assert result == {
        "action_id": action_id, "state": "verified",
        "erp_refs": {"document_type": "quotation", "document_id": "Q-1"},
        "verification": {"passed": True, "detail": ""}}
    assert writes == [{"erp_op": "create_quotation", "key": action_id, "case_id": sub.case_id}]
    assert sub.history(action_id)[-4:] == [
        ("pending_approval", "approved"), ("approved", "executing"), ("executing", "executed"), ("executed", "verified")]
    (execution,) = sub.evidence("execution")
    assert execution["data"]["document_number"] == "Q-1" and execution["action_id"] == action_id
    (verification,) = sub.evidence("verification")
    assert verification["data"]["passed"] is True
    assert chain.verify(sub.case_id).ok


def test_ac2_pending_stays_until_a_qualified_decider_approves(sub):
    writes = _install(sub)
    action_id = _ready(sub)
    before = sub.snapshot()
    assert _call(sub, action_id) == {"action_id": action_id, "state": "pending_approval", "erp_refs": {}, "verification": {}}
    assert writes == [] and sub.snapshot() == before
    _decide(sub)
    assert _call(sub, action_id)["state"] == "verified"
    (approval,) = sub.evidence("approval")
    assert approval["data"]["decision"] == "approved" and approval["data"]["decided_by"] == MANAGER
    assert approval["data"]["decider_role"] == "sales_manager"
    assert ("pending_approval", "approved") in sub.history(action_id) and len(writes) == 1


def test_ac3_a_different_payload_hash_is_not_approved(sub):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub, payload_hash="0" * 64)
    with pytest.raises(ToolError) as caught:
        _call(sub, action_id)
    assert caught.value.code == "NOT_APPROVED"
    assert writes == [] and sub.record(action_id)["state"] == "pending_approval"
    (denial,) = sub.evidence("guard_denial")
    assert denial["data"]["code"] == "NOT_APPROVED" and denial["data"]["tool"] == "execute_action"


def test_ac4_a_verified_action_returns_the_stored_result(sub):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    first = _call(sub, action_id)
    evidence = sub.evidence()
    assert _call(sub, action_id) == first
    assert len(writes) == 1 and sub.evidence() == evidence


def test_ac5_a_read_back_mismatch_fails_the_action(sub):
    _install(sub, passed=False)
    action_id = _ready(sub)
    _decide(sub)
    result = _call(sub, action_id)
    assert result["state"] == "failed" and result["verification"]["passed"] is False
    record = sub.record(action_id)
    assert record["state"] == "failed" and record["verification"]["passed"] is False
    assert sub.evidence("verification")[0]["data"]["passed"] is False
