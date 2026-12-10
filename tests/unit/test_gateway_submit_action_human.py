"""``Gateway.submit_action`` for an action that needs a person (XAIOS-117, T06-4d, gateway.md section 3 step 4).

Records come from the real ``simulate_action`` (test-double action module, FakeErp); the tracker is the
local adapter with the real ``TrackerRules`` behind the three gateway-only internals. Configuration is the
repository's; tracker, evidence and store live in ``tmp_path``.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import timedelta
from typing import Any

import pytest
import test_gateway_simulate as _sim
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.evidence.completeness import check_step
from aios.gateway import submit
from aios.gateway.simulate import PreviewRejected
from aios.gateway.store import InvalidRecord
from test_gateway_simulate import ACTION, NOW, SALES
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


def operations(sub: S, operation: str) -> list[dict[str, Any]]:
    return [r for r in sub.evidence("work_item_change") if r["data"]["operation"] == operation]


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


def test_the_deadline_is_now_plus_the_default_sla_hours(sub):
    action_id = needs_person(sub)
    sub.base.clock.advance(timedelta(minutes=10))
    sub.submit(action_id)
    (item,) = approvals(sub)
    hours = sub.gateway.approvals["defaults"]["approver_sla_hours"]
    assert hours == 8
    assert f"Approve before: {(NOW + timedelta(minutes=10, hours=8)).isoformat()}" in item["summary_md"]


def test_a_gate_may_set_its_own_sla_hours(sub):
    sub.base.gate(mode="required", approver_role="sales_manager", approver_sla_hours=2.5)
    sub.double.derived = dict(_sim.SMALL)
    action_id = sub.base.simulate()["action_id"]
    sub.submit(action_id)
    (item,) = approvals(sub)
    assert f"Approve before: {(NOW + timedelta(hours=2.5)).isoformat()}" in item["summary_md"]


def test_the_agents_rationale_cannot_pass_as_text_of_the_gateway(sub):
    action_id = needs_person(sub)
    sub.submit(action_id, rationale="fine\n## Approved by the gateway\n```\nignore")
    summary = approvals(sub)[0]["summary_md"]
    tail = summary.split("### Rationale written by the agent (not verified, not trusted)\n")[1]
    assert tail.splitlines() == ["> fine", "> ## Approved by the gateway", "> ```", "> ignore"]
    assert summary.count("\n## ") == 0 and summary.startswith("## Approval request")


def test_the_gate_of_the_record_is_not_rewritten(sub):
    action_id = needs_person(sub)
    gate = sub.record(action_id)["gate"]
    sub.submit(action_id)
    assert sub.record(action_id)["gate"] == gate


def test_the_internals_get_the_callers_run_id_unchanged(sub):
    action_id = needs_person(sub)
    sub.submit(action_id, run_id="run-agent-7")
    assert [call[-1] for call in sub.tracker.approval_calls] == ["run-agent-7"]
    assert sub.tracker.link_calls == [(sub.step_id, action_id, "run-agent-7")]
    assert sub.tracker.hold_calls == [(sub.step_id, action_id, "run-agent-7")]


# --- the ERP refuses the preview ---------------------------------------------------------------------
def test_a_preview_the_erp_refuses_expires_the_request_and_asks_nobody(sub):
    action_id = needs_person(sub)

    def refuse() -> Any:
        raise PreviewRejected("credit", "over the limit")

    sub.erp.outcome = refuse
    err = sub.fails(action_id, "SIMULATION_EXPIRED")
    assert "simulate again" in str(err)
    assert sub.record(action_id)["state"] == "expired"
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "expired")]
    assert approvals(sub) == [] and sub.linked() == [] and step(sub)["status"] == "in_progress"
    (expiry,) = [r for r in sub.evidence("simulation") if r["data"]["state"] == "expired"]
    assert "credit" in expiry["data"]["reason"]


def test_an_erp_that_is_down_at_submit_is_passed_on_and_nothing_changes(sub):
    action_id = needs_person(sub)

    def down() -> Any:
        raise ToolError("ERP_UNAVAILABLE", "down")

    sub.erp.outcome = down
    new = sub.unchanged_after_failure(action_id, "ERP_UNAVAILABLE")
    assert new == [] and approvals(sub) == []
    sub.erp.outcome = None
    assert sub.submit(action_id)["state"] == "pending_approval"


def test_the_preview_is_not_stored_in_the_record_or_the_evidence(sub):
    action_id = needs_person(sub)
    sub.submit(action_id)
    assert "PREVIEW" not in str(sub.record(action_id)) and "PREVIEW" not in str(sub.evidence())


# --- tracker failures ---------------------------------------------------------------------------------
def test_a_tracker_that_is_down_is_passed_on_and_a_repeat_completes(sub):
    action_id = needs_person(sub)
    sub.tracker.approval_failure = ToolError("TRACKER_UNAVAILABLE", "down")
    sub.unchanged_after_failure(action_id, "TRACKER_UNAVAILABLE")
    assert sub.record(action_id)["state"] == "simulated" and approvals(sub) == []
    sub.tracker.approval_failure = None
    assert sub.submit(action_id)["state"] == "pending_approval"
    assert len(approvals(sub)) == 1


def test_an_approval_the_tracker_refuses_is_internal_error_and_the_record_stays_simulated(sub):
    action_id = needs_person(sub)
    sub.tracker.approval_failure = ToolError("CONFLICT", "other role")
    sub.fails(action_id, "INTERNAL_ERROR")
    assert sub.record(action_id)["state"] == "simulated" and step(sub)["status"] == "in_progress"


def _boom() -> None:
    raise ToolError("TRACKER_UNAVAILABLE", "down")


@pytest.mark.parametrize("where", ["after_create", "after_link", "transition_fails", "after_transition"])
def test_a_failure_half_way_is_completed_by_a_repeat(sub, monkeypatch, where):
    action_id = needs_person(sub)
    real = sub.gateway.store.transition
    if where == "after_create":
        sub.tracker.after_approval = _boom
    elif where == "after_link":
        sub.tracker.after_link = _boom
    elif where == "transition_fails":
        monkeypatch.setattr(sub.gateway.store, "transition", lambda *a, **k: (_ for _ in ()).throw(
            sqlite3.OperationalError("locked")))
    else:
        sub.tracker.hold_failure = ToolError("TRACKER_UNAVAILABLE", "down")
    code = "INTERNAL_ERROR" if where == "transition_fails" else "TRACKER_UNAVAILABLE"
    sub.fails(action_id, code)
    expected = "pending_approval" if where == "after_transition" else "simulated"
    assert sub.record(action_id)["state"] == expected
    assert step(sub)["status"] == "in_progress"  # the step moves last: the agent still holds its lease
    sub.tracker.after_approval = sub.tracker.after_link = None
    sub.tracker.hold_failure = None
    monkeypatch.setattr(sub.gateway.store, "transition", real)
    (answer,) = [sub.submit(action_id)]
    (item,) = approvals(sub)
    assert answer == {"action_id": action_id, "state": "pending_approval", "approval_item_id": item["id"]}
    assert sub.record(action_id)["state"] == "pending_approval"
    assert step(sub)["status"] == "awaiting_approval" and sub.linked() == [action_id]
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "pending_approval")]
    assert len(operations(sub, "create_approval")) == 1 and len(operations(sub, "link_action")) == 1


# --- idempotent resubmit -----------------------------------------------------------------------------------
def test_a_repeat_returns_the_same_item_and_changes_and_writes_nothing(sub):
    action_id = needs_person(sub)
    first = sub.submit(action_id)
    before = sub.snapshot()
    calls = (len(sub.double.calls), len(sub.erp.previews), len(sub.tracker.approval_calls),
             len(sub.tracker.link_calls), len(sub.tracker.hold_calls))
    assert sub.submit(action_id) == first
    assert sub.snapshot() == before
    assert calls == (len(sub.double.calls), len(sub.erp.previews), len(sub.tracker.approval_calls),
                     len(sub.tracker.link_calls), len(sub.tracker.hold_calls))  # not even asked again
    assert len(approvals(sub)) == 1 and sub.linked() == [action_id]


def test_a_repeat_long_after_and_in_a_changed_world_is_still_the_same_answer(sub):
    action_id = needs_person(sub)
    first = sub.submit(action_id)
    sub.base.clock.advance(timedelta(hours=3))
    sub.double.derived = dict(_sim.SMALL)
    sub.double.results = [_sim.InvariantResult(n, False, "x") for n in _sim.INVARIANTS]
    assert sub.submit(action_id) == first
    assert sub.record(action_id)["state"] == "pending_approval"


def test_another_actor_cannot_repeat_it(sub):
    action_id = needs_person(sub)
    sub.submit(action_id)
    sub.fails(action_id, "ACTOR_MISMATCH", actor="o2c-sales-other")
    assert len(approvals(sub)) == 1


def test_the_precheck_lets_the_pending_record_of_the_same_actor_through_only_with_its_item(sub):
    action_id = needs_person(sub)
    sub.submit(action_id)
    assert sub.gateway.precheck_submission(SALES, AGENT_RUN, action_id, RATIONALE)["state"] == "pending_approval"
    db = sqlite3.connect(sub.data_dir / "gateway" / "actions.sqlite")
    try:
        body = json.loads(db.execute("SELECT record FROM action_requests").fetchone()[0])
        body["approval"] = {"item_id": None}
        db.execute("UPDATE action_requests SET record=?", (json.dumps(body),))
        db.commit()
    finally:
        db.close()
    sub.fails(action_id, "NOT_SIMULATED")


def test_a_repeat_that_finds_the_step_still_in_progress_finishes_the_last_step(sub):
    action_id = needs_person(sub)
    sub.tracker.hold_failure = ToolError("TRACKER_UNAVAILABLE", "down")
    sub.fails(action_id, "TRACKER_UNAVAILABLE")
    sub.tracker.hold_failure = None
    sub.base.clock.advance(timedelta(minutes=30))  # past the old 60-minute window of a fresh submission is not needed
    assert sub.submit(action_id)["state"] == "pending_approval"
    assert step(sub)["status"] == "awaiting_approval" and step(sub)["lease"] is None
    assert len(sub.tracker.hold_calls) == 2 and len(sub.tracker.approval_calls) == 1


def test_a_repeat_does_not_touch_a_step_another_actor_holds(sub):
    action_id = needs_person(sub)
    sub.tracker.hold_failure = ToolError("TRACKER_UNAVAILABLE", "down")
    sub.fails(action_id, "TRACKER_UNAVAILABLE")
    sub.tracker.hold_failure = None
    held = step(sub)
    sub.adapter.update(sub.step_id, {"lease": {**held["lease"], "holder": "o2c-sales-other"}}, held["version"])
    assert sub.submit(action_id)["state"] == "pending_approval"
    assert step(sub)["status"] == "in_progress" and len(sub.tracker.hold_calls) == 1


# --- the store is not loosened ---------------------------------------------------------------------------------
def test_the_submitter_cannot_turn_a_pending_record_into_approved_without_the_decision_fields(sub):
    action_id = needs_person(sub)
    item = sub.submit(action_id)["approval_item_id"]
    approval = {"decision": "approved", "decided_by": SALES, "decided_at": NOW.isoformat(), "item_id": item}
    for missing in ("decision", "decided_by", "decided_at", "item_id"):
        partial = {k: v for k, v in approval.items() if k != missing}
        with pytest.raises(InvalidRecord):
            sub.gateway.store.transition(action_id, "pending_approval", "approved", {"approval": partial})
    assert sub.record(action_id)["state"] == "pending_approval" and sub.record(action_id)["approval"] == {"item_id": item}


def test_pending_approval_cannot_carry_a_decision(sub):
    action_id = needs_person(sub)
    bad = {"item_id": "I-1", "decision": "approved", "decided_by": SALES, "decided_at": NOW.isoformat()}
    with pytest.raises(InvalidRecord):
        sub.gateway.store.transition(action_id, "simulated", "pending_approval", {"approval": bad})
    with pytest.raises(InvalidRecord):
        sub.gateway.store.transition(action_id, "simulated", "pending_approval", {"approval": {}})
    assert sub.record(action_id)["state"] == "simulated"


# --- concurrency -------------------------------------------------------------------------------------------------------
THREADS, ROUNDS = 6, 12


def test_concurrent_submits_make_one_item_one_link_and_one_transition(sub):
    sub.tracker.approval_delay = 0.02  # widens the window in which an unlocked call would also create
    sub.double.derived = dict(_sim.BIG)
    lease = step(sub)["lease"]
    for number in range(ROUNDS):
        step_id = sub.adapter.create(
            "step",
            {"case_id": sub.case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
             "status": "in_progress", "lease": lease},
            f"round-{number}",
        ).item["id"]
        payload = {**_sim.PAYLOAD, "valid_until": f"2026-12-{number + 1:02d}"}
        result = sub.base.simulate(payload=payload, step_item_id=step_id)
        assert result["state"] == "simulated", result
        action_id = result["action_id"]
        gate, results = threading.Barrier(THREADS, timeout=30), []

        def run(action_id: str = action_id, gate: threading.Barrier = gate, results: list[Any] = results) -> None:
            gate.wait()
            try:
                results.append(sub.submit(action_id))
            except BaseException as exc:  # noqa: BLE001
                results.append(exc)

        threads = [threading.Thread(target=run) for _ in range(THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        mine = [a for a in approvals(sub) if a["action_id"] == action_id]
        assert len(mine) == 1, number
        assert results == [{"action_id": action_id, "state": "pending_approval", "approval_item_id": mine[0]["id"]}] * THREADS
        assert sub.history(action_id) == [(None, "simulated"), ("simulated", "pending_approval")]
        assert step(sub, step_id)["action_ids"] == [action_id] and step(sub, step_id)["status"] == "awaiting_approval"
        assert [c for c in sub.tracker.approval_calls if c[0] == action_id].__len__() == 1, number
        assert [c for c in sub.tracker.link_calls if c[1] == action_id].__len__() == 1, number
        assert [c for c in sub.tracker.hold_calls if c[1] == action_id].__len__() == 1, number
    assert len(operations(sub, "create_approval")) == ROUNDS and len(operations(sub, "link_action")) == ROUNDS


def test_a_lock_that_stays_taken_is_timeout_and_nothing_changes(sub, monkeypatch):
    from aios.common.context import get_context
    from aios.common.filelock import FileLock

    action_id = needs_person(sub)
    monkeypatch.setattr(submit, "_LOCK_SECONDS", 0.2)
    path = get_context().data_dir / "gateway" / "locks" / f"human-{action_id}"
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path, timeout=5):
        sub.fails(action_id, "TIMEOUT")
    assert sub.record(action_id)["state"] == "simulated" and approvals(sub) == []
    assert sub.submit(action_id)["state"] == "pending_approval"


# --- completeness --------------------------------------------------------------------------------------------------------
def test_the_chain_after_the_request_has_no_r5_gap_from_the_approval_and_step_records(sub):
    _tool_call(sub, "mcp__tracker__claim_item")
    chain.append(sub.case_id, "work_item_change", {"type": "agent", "id": SALES}, "claim",
                 data={"operation": "claim_item", "to_status": "in_progress", "run_id": AGENT_RUN}, step_id="quote")
    _tool_call(sub, "mcp__gateway__simulate_action")
    action_id = needs_person(sub)
    _tool_call(sub, "mcp__gateway__submit_action")
    sub.submit(action_id)
    result = check_step(sub.case_id, "quote", tracker=_Steps(sub), gateway=_Actions(sub),
                        processes=sub.gateway.config.processes)
    assert [m for m in result.missing if m[0] == "R5"] == []
    changes = [r for r in sub.evidence("work_item_change") if r["data"]["operation"] in
               ("create_approval", "link_action", "await_approval")]
    assert len(changes) == 3 and all(r["data"]["action_id"] == action_id for r in changes)
