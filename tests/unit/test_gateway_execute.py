"""``Gateway.execute_action`` (XAIOS-62, gateway.md section 4): one test per acceptance criterion.

Records come from the real ``simulate_action`` and ``submit_action`` (test-double action module of
``quote.issue``, FakeErp with a write); the tracker is the local adapter with the real ``TrackerRules``.
Everything lives in ``tmp_path``.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from aios.common import clock
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.tools import gate
from test_gateway_simulate import ACTION, INVARIANTS, MODULE, SALES
from test_gateway_submit_action import AGENT_RUN, S, env, sub  # noqa: F401 - fixtures
from test_gateway_submit_action_human import needs_person

MANAGER = "human:sales.mgr"


def _install(
    sub: S, passed: bool = True, compensation: Callable[[], None] | None = None
) -> list[dict[str, Any]]:
    """ERP write and read-back doubles; returns the list of ERP calls.

    As in the real adapter an unknown operation is refused; ``cancel_quotation`` is known only with a ``compensation``.
    """
    writes: list[dict[str, Any]] = []

    def execute(erp_op: str, payload: Any, derived: Any, *, case_id: str, idempotency_key: str) -> dict[str, Any]:
        writes.append({"erp_op": erp_op, "key": idempotency_key, "case_id": case_id})
        if erp_op == "cancel_quotation" and compensation is not None:
            writes[-1]["payload"] = payload
            compensation()
            return dict(payload)
        if erp_op != "create_quotation":
            raise ValueError(f"the mock ERP has no write for {erp_op}")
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
        "verification": {"passed": True, "detail": "", "at": clock.now().isoformat()}}
    assert writes == [{"erp_op": "create_quotation", "key": action_id, "case_id": sub.case_id}]
    assert sub.history(action_id)[-4:] == [
        ("pending_approval", "approved"), ("approved", "executing"), ("executing", "executed"), ("executed", "verified")]
    (execution,) = sub.evidence("execution")
    assert execution["data"]["document_number"] == "Q-1" and execution["action_id"] == action_id
    (verification,) = sub.evidence("verification")
    assert verification["data"]["passed"] is True
    assert chain.verify(sub.case_id).ok


def _set_case(sub: S, status: str) -> None:
    sub.adapter.transition(sub.case_id, status, sub.adapter.get(sub.case_id)["version"])


def test_d74_ac1_a_cancelled_case_executes_nothing(sub):
    writes = _install(sub)
    auto = sub.simulate()
    assert sub.submit(auto)["state"] == "approved"
    pending = _ready(sub)
    _decide(sub)  # the person approved the approval item before the case was cancelled
    _set_case(sub, "cancelled")
    before = sub.snapshot()
    for action_id, state in ((auto, "approved"), (pending, "pending_approval")):
        with pytest.raises(ToolError) as caught:
            _call(sub, action_id)
        assert caught.value.code == "INVALID_STATUS"
        assert sub.record(action_id)["state"] == state
    assert writes == [] and len(sub.evidence("approval")) == 1  # only the auto approval of submit; no decision written
    denials = sub.evidence("guard_denial")
    assert [(d["action_id"], d["data"]["rule"], d["data"]["case_status"]) for d in denials] == [
        (auto, "case_status", "cancelled"), (pending, "case_status", "cancelled")]
    assert len(sub.snapshot()[1]) == len(before[1]) + 2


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


def test_ac6_failed_read_back_is_compensated(sub):
    writes = _install(sub, passed=False, compensation=lambda: None)
    action_id = _ready(sub)
    _decide(sub)
    result = _call(sub, action_id)
    assert result["state"] == "compensated" and result["verification"]["passed"] is False
    assert sub.record(action_id)["state"] == "compensated"
    assert sub.record(action_id)["execution"]["idempotency_key"] == action_id
    assert writes[1:] == [{
        "erp_op": "cancel_quotation", "key": f"{action_id}:compensation", "case_id": sub.case_id,
        "payload": {"document_type": "quotation", "document_id": "Q-1"}}]
    assert sub.history(action_id)[-2:] == [("executed", "failed"), ("failed", "compensated")]
    assert len(sub.evidence("execution")) == 1
    assert sub.evidence("verification")[0]["data"]["passed"] is False
    (compensation,) = sub.evidence("compensation")
    assert compensation["data"]["idempotency_key"] == f"{action_id}:compensation"
    assert chain.verify(sub.case_id).ok


class _Killed(BaseException):
    """The gateway process dies: not an ``Exception``, so nothing records the outcome of the write."""


def test_ac7_executing_is_resumed_with_the_same_key(sub):
    _install(sub)  # the read-back double
    documents: dict[str, dict[str, Any]] = {}  # the ERP: one document per idempotency key
    keys: list[str] = []
    before_write: list[BaseException] = []
    interruptions: list[BaseException] = [_Killed(), ToolError("ERP_UNAVAILABLE", "down")]  # after the write

    def execute(erp_op: str, payload: Any, derived: Any, *, case_id: str, idempotency_key: str) -> dict[str, Any]:
        keys.append(idempotency_key)
        if before_write:
            raise before_write.pop(0)
        refs = documents.setdefault(idempotency_key, {"document_type": "quotation", "document_id": f"Q-{len(documents) + 1}"})
        if interruptions:
            raise interruptions.pop(0)
        return dict(refs)

    sub.erp.execute = execute  # type: ignore[attr-defined]
    sub.erp.recorded_write = lambda erp_op, *, idempotency_key: idempotency_key in documents  # type: ignore[attr-defined]
    action_id = _ready(sub)
    _decide(sub)
    with pytest.raises(_Killed):
        _call(sub, action_id)
    assert sub.record(action_id)["state"] == "executing" and len(documents) == 1
    sub.double.calls.clear()
    with pytest.raises(ToolError) as caught:
        _call(sub, action_id)
    assert caught.value.code == "ERP_UNAVAILABLE" and sub.record(action_id)["state"] == "executing"
    result = _call(sub, action_id)
    assert result["state"] == "verified" and result["erp_refs"] == {"document_type": "quotation", "document_id": "Q-1"}
    assert keys == [action_id] * 3 and len(documents) == 1
    assert sub.double.calls == []  # neither derived nor checked again
    assert sub.record(action_id)["execution"]["attempts"] == 2
    assert sub.history(action_id)[-3:] == [("approved", "executing"), ("executing", "executed"), ("executed", "verified")]
    assert len(sub.evidence("execution")) == 1 and chain.verify(sub.case_id).ok

    # An error of a resumed write: a retryable one leaves it to resume again, any other one is final.
    for name, error, state in (
        ("timeout", ToolError("TIMEOUT", "slow"), "executing"),
        ("refused", ToolError("SCHEMA_VIOLATION", "refused"), "failed"),
    ):
        _new_case(sub, name)
        action_id = _ready(sub)
        _decide(sub)
        interruptions[:] = [_Killed(), error]
        with pytest.raises(_Killed):
            _call(sub, action_id)
        if state == "executing":
            with pytest.raises(ToolError) as caught:
                _call(sub, action_id)
            assert caught.value.code == "TIMEOUT" and sub.record(action_id)["state"] == state, name
            assert _call(sub, action_id)["state"] == "verified", name
        else:
            assert _call(sub, action_id)["state"] == state == sub.record(action_id)["state"], name
        assert action_id in documents and chain.verify(sub.case_id).ok, name

    # Interrupted before the write: everything is checked again, and only then is it written.
    blocked = [InvariantResult(name, name != INVARIANTS[0], "blocked since") for name in INVARIANTS]
    for name, results, state in (("still valid", sub.double.results, "verified"), ("blocked", blocked, "failed")):
        _new_case(sub, name)
        action_id = _ready(sub)
        _decide(sub)
        before_write.append(_Killed())
        with pytest.raises(_Killed):
            _call(sub, action_id)
        assert sub.record(action_id)["state"] == "executing" and action_id not in documents, name
        sub.double.results, sent = results, len(keys)
        result = _call(sub, action_id)
        assert result["state"] == state == sub.record(action_id)["state"], name
        assert (action_id in documents) == (state == "verified") == (len(keys) == sent + 1), name
        assert chain.verify(sub.case_id).ok, name
    (execution,) = sub.evidence("execution")
    assert execution["data"]["state"] == "failed" and INVARIANTS[0] in execution["data"]["error"]


def _new_case(sub: S, name: str) -> None:
    """A further case with its own claimed step, so one test can run a second action."""
    case_id = sub.adapter.create("case", {"process_id": "o2c", "title": name}, name).item["id"]
    held = sub.adapter.get(sub.step_id)
    lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (clock.now() + timedelta(minutes=20)).isoformat()}
    step_id = sub.adapter.create(
        "step",
        {"case_id": case_id, "process_id": held["process_id"], "step_id": held["step_id"], "role": held["role"],
         "status": "in_progress", "lease": lease},
        f"step-{name}",
    ).item["id"]
    sub.case_id = sub.base.case_id = case_id
    sub.step_id = sub.base.step_id = step_id


def test_ac8_failed_compensation_stays_failed(sub):
    def refuse() -> None:
        raise ToolError("ERP_UNAVAILABLE", "down")

    for name, compensation in (("raises", refuse), ("no adapter function", None)):
        _new_case(sub, name)
        writes = _install(sub, passed=False, compensation=compensation)
        action_id = _ready(sub)
        _decide(sub)
        first = _call(sub, action_id)
        assert first["state"] == "failed" and sub.record(action_id)["state"] == "failed", name
        assert [w["erp_op"] for w in writes] == ["create_quotation", "cancel_quotation"], name
        assert sub.evidence("compensation") == [], name
        # The failed read-back also lowers the autonomy level (XAIOS-229), which has its own exception records.
        # Only that record is left out: this tracker double opens no work item, so there is no other one.
        (exception,) = [
            e for e in sub.evidence("exception") if e["data"].get("exception_type") != "autonomy_downgrade"
        ]
        assert exception["action_id"] == action_id, name
        assert exception["data"]["idempotency_key"] == f"{action_id}:compensation", name
        evidence = sub.evidence()
        assert _call(sub, action_id) == first, name
        assert len(writes) == 2 and sub.evidence() == evidence, name
        assert chain.verify(sub.case_id).ok, name


def test_ac9_executed_is_resumed_with_the_read_back_only(sub, monkeypatch):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    module = sys.modules[MODULE]
    verify = module.verify

    def killed(payload: Any, derived: Any, refs: Any, erp: Any) -> VerificationResult:
        raise _Killed()

    def unavailable(payload: Any, derived: Any, refs: Any, erp: Any) -> VerificationResult:
        raise ToolError("ERP_UNAVAILABLE", "down")

    monkeypatch.setattr(module, "verify", killed)  # the process dies after the write, before the read-back is stored
    with pytest.raises(_Killed):
        _call(sub, action_id)
    assert sub.record(action_id)["state"] == "executed" and len(writes) == 1
    monkeypatch.setattr(module, "verify", unavailable)  # the ERP cannot be asked for the read-back
    with pytest.raises(ToolError) as caught:
        _call(sub, action_id)
    assert caught.value.code == "ERP_UNAVAILABLE"
    assert sub.record(action_id)["state"] == "executed" and len(writes) == 1
    monkeypatch.setattr(module, "verify", verify)
    sub.double.calls.clear()
    result = _call(sub, action_id)
    assert result["state"] == "verified" and result["erp_refs"] == {"document_type": "quotation", "document_id": "Q-1"}
    assert len(writes) == 1 and sub.double.calls == []  # no second write, nothing derived or checked again
    assert sub.history(action_id)[-2:] == [("executing", "executed"), ("executed", "verified")]
    assert len(sub.evidence("execution")) == 1 and len(sub.evidence("verification")) == 1
    assert chain.verify(sub.case_id).ok


def test_d74_ac3_an_executed_request_is_read_back_on_a_cancelled_case(sub, monkeypatch):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    module = sys.modules[MODULE]
    verify = module.verify

    def killed(payload: Any, derived: Any, refs: Any, erp: Any) -> VerificationResult:
        raise _Killed()

    monkeypatch.setattr(module, "verify", killed)
    with pytest.raises(_Killed):
        _call(sub, action_id)
    assert sub.record(action_id)["state"] == "executed"
    monkeypatch.setattr(module, "verify", verify)
    _set_case(sub, "cancelled")
    assert _call(sub, action_id)["state"] == "verified"
    assert len(writes) == 1 and sub.evidence("guard_denial") == []


def test_a_read_back_failure_lowers_autonomy_and_a_restored_level_stays(sub):
    """XAIOS-229: the downgrade after execute, then a person deletes the entry and it is counted again."""
    sub.tracker.open_gateway_exception = sub.tracker.rules.open_gateway_exception  # type: ignore[attr-defined]
    assert sub.gateway.autonomy["grants"][ACTION]["level"] == 3
    _install(sub, passed=False, compensation=lambda: None)
    action_id = _ready(sub)
    _decide(sub)
    assert _call(sub, action_id)["state"] == "compensated"

    state_path = sub.data_dir / "gateway" / "autonomy_state.json"

    def downgrade_evidence() -> list[dict[str, Any]]:
        return [e for e in sub.evidence("exception") if e["data"].get("exception_type") == "autonomy_downgrade"]

    assert json.loads(state_path.read_text(encoding="utf-8")) == {ACTION: 2}
    assert len(downgrade_evidence()) == 1
    (item,) = sub.adapter.search(type="exception")
    assert item["status"] == "open" and item["case_id"] == sub.case_id

    state_path.write_text("{}", encoding="utf-8")  # the person restores the level
    sub.base.clock.advance(timedelta(hours=1))  # the failure stays inside the 7 day window
    engine.start(erp=sub.erp, tracker=sub.tracker.rules)  # a gateway start evaluates again

    assert json.loads(state_path.read_text(encoding="utf-8")) == {}
    assert len(downgrade_evidence()) == 1
    assert [i["id"] for i in sub.adapter.search(type="exception")] == [item["id"]]


# --- D62 (XAIOS-259): an approval given by policy is evaluated again at execute -------------------------
def test_d62_auto_approved_request_expires_after_downgrade(sub):
    writes = _install(sub)
    action_id = sub.simulate()
    sub.submit(action_id)
    assert sub.record(action_id)["approval"]["decision"] == "auto_by_policy"
    sub.downgrade(2)
    before = len(sub.evidence("guard_denial"))
    with pytest.raises(ToolError) as caught:
        _call(sub, action_id)
    assert caught.value.code == "EXPIRED"
    assert sub.record(action_id)["state"] == "expired" and writes == []
    denials = sub.evidence("guard_denial")
    assert len(denials) == before + 1 and denials[-1]["data"]["rule"] == "autonomy"
    assert chain.verify(sub.case_id).ok


def test_d62_auto_approved_request_executes_without_downgrade(sub):
    writes = _install(sub)
    action_id = sub.simulate()
    sub.submit(action_id)
    assert _call(sub, action_id)["state"] == "verified"
    assert len(writes) == 1


def test_d62_human_approved_request_is_not_reevaluated(sub):
    writes = _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    sub.downgrade(2)
    assert _call(sub, action_id)["state"] == "verified"
    assert len(writes) == 1


def test_xaios293_downgrade_does_not_rebuild_a_missing_case_chain(sub, capsys):
    """D65 note: the evidence goes to ``_platform``; the deleted chain file stays deleted."""
    sub.tracker.open_gateway_exception = sub.tracker.rules.open_gateway_exception  # type: ignore[attr-defined]
    sub.double.results = [InvariantResult(INVARIANTS[0], False, "inactive")]
    for _ in range(5):  # the invariant_violation_spike trigger: five rejected requests
        assert sub.base.simulate()["state"] == "rejected"
    path = sub.data_dir / "evidence" / f"{sub.case_id}.jsonl"
    path.unlink()  # the chain is gone; the gateway starts, suspends itself and evaluates the downgrade

    engine.start(erp=sub.erp, tracker=sub.tracker.rules)

    state = json.loads((sub.data_dir / "gateway" / "autonomy_state.json").read_text(encoding="utf-8"))
    assert state == {ACTION: 2} and not path.exists()
    (flag,) = json.loads((sub.data_dir / "gateway" / "suspended.json").read_text(encoding="utf-8"))["breaks"]
    assert flag["case_id"] == sub.case_id and flag["reason"] == "missing"

    def downgrades() -> list[dict[str, Any]]:
        return [e for e in chain.read("_platform", kinds=["exception"]) if e["data"]["exception_type"] == "autonomy_downgrade"]

    (evidence,) = downgrades()
    assert evidence["data"]["case_id"] == sub.case_id and evidence["data"]["action_type"] == ACTION
    assert evidence["data"]["action_id"] and evidence["data"]["trigger"] == "invariant_violation_spike"
    assert sorted(i["exception_type"] for i in sub.adapter.search(type="exception")) == [
        "invariant_rejected", "other"]
    engine.start(erp=sub.erp, tracker=sub.tracker.rules)  # evaluated again: nothing is rewritten
    assert len(downgrades()) == 1 and not path.exists()
    capsys.readouterr()
    assert gate.main(["resume", "--as", "human:ops.duty", "--reason", "x"]) == 1
    assert sub.case_id in capsys.readouterr().err
