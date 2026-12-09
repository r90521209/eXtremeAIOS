"""Second adversarial tester suite for XAIOS-108 (gateway store record rules G1 to G8).

Raw store calls and injected records only; all data lives in tmp_path.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aios.common import context
from aios.gateway.store import ActionStore, IllegalTransition, InvalidRecord

AT = datetime(2026, 12, 9, 9, 0, tzinfo=UTC).isoformat()
AUTO_GATE = {"mode": "off", "approval_required": False}
GATE = {"mode": "required", "approval_required": True}
AUTO = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": AT}
PENDING = {"item_id": "AP-1"}
HUMAN = {"item_id": "AP-1", "decided_by": "boss", "decision": "approved", "decided_at": AT}
REJECTED = {**HUMAN, "decision": "rejected"}
EXEC = {"erp_op": "create_quote", "idempotency_key": "A1", "attempts": 2, "erp_refs": {"q": {"id": "Q1"}}}
VERIFY = {"passed": True, "detail": "read back"}


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def _record(**extra: Any) -> dict[str, Any]:
    return {
        "action_id": "A1",
        "tenant_id": "t-test",
        "case_id": "C-1",
        "step_item_id": "S-1",
        "action_type": "create_quote",
        "actor": "agent-1",
        "state": "simulated",
        "payload": {"lines": [{"qty": 1}]},
        "payload_hash": "h",
        "created_at": AT,
        "policy_version": "p1",
        **extra,
    }


def _dump(store: ActionStore) -> tuple[str, list[Any]]:
    db = sqlite3.connect(store.path)
    try:
        record = db.execute("SELECT record FROM action_requests").fetchone()[0]
        return record, db.execute("SELECT * FROM state_history ORDER BY seq").fetchall()
    finally:
        db.close()


def _inject(store: ActionStore, state: str | None = None, **fields: Any) -> None:
    db = sqlite3.connect(store.path)
    try:
        with db:
            record = json.loads(db.execute("SELECT record FROM action_requests").fetchone()[0])
            record.update(fields)
            if state:
                record["state"] = state
            db.execute("UPDATE action_requests SET state = ?, record = ?", (record["state"], json.dumps(record)))
    finally:
        db.close()


def _auto() -> ActionStore:
    store = ActionStore()
    store.create(_record(gate=AUTO_GATE))
    return store


def _pending() -> ActionStore:
    store = ActionStore()
    store.create(_record(gate=GATE))
    store.transition("A1", "simulated", "pending_approval", {"approval": dict(PENDING)})
    return store


def _executing() -> ActionStore:
    store = _auto()
    store.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    store.transition("A1", "approved", "executing", {"execution": dict(EXEC)})
    return store


def _refuse(store: ActionStore, frm: str, to: str, changes: Any, exc: type[Exception] = InvalidRecord) -> None:
    before = _dump(store)
    with pytest.raises(exc):
        store.transition("A1", frm, to, changes)
    assert _dump(store) == before, "a refused transition changed the record or the history"


# ---- finding: a blank decider or a non-timestamp still passes ---------------------------------
@pytest.mark.xfail(strict=True, reason="XAIOS-108 finding: decided_by '' or blank is accepted, so 'who approved' is not enforced")
@pytest.mark.parametrize("who", ["", "   "])
def test_blank_decided_by_must_be_refused(who: str) -> None:
    _refuse(_pending(), "pending_approval", "approved", {"approval": {**HUMAN, "decided_by": who}})


@pytest.mark.xfail(strict=True, reason="XAIOS-108 finding: decided_at is any string ('' or 'not a time') ")
@pytest.mark.parametrize("when", ["", "yesterday"])
def test_non_timestamp_decided_at_must_be_refused(when: str) -> None:
    _refuse(_pending(), "pending_approval", "approved", {"approval": {**HUMAN, "decided_at": when}})


@pytest.mark.xfail(strict=True, reason="XAIOS-108 finding: blank decided_by also accepted on denial and auto_by_policy")
def test_blank_decided_by_on_denial_and_auto_must_be_refused() -> None:
    _refuse(_pending(), "pending_approval", "denied", {"approval": {**REJECTED, "decided_by": ""}})
    _refuse(_auto(), "simulated", "approved", {"approval": {**AUTO, "decided_by": ""}})


# ---- holes that must stay closed ---------------------------------------------------------------
@pytest.mark.parametrize("decision", ["maybe", "APPROVED", "", 1, True, ["approved"]])
def test_decision_outside_the_enum_is_refused(decision: Any) -> None:
    _refuse(_pending(), "pending_approval", "approved", {"approval": {**HUMAN, "decision": decision}})


@pytest.mark.parametrize("item", [5, 1.5, True, ["AP-1"], {"a": 1}])
def test_item_id_of_another_type_is_refused(item: Any) -> None:
    _refuse(_pending(), "pending_approval", "approved", {"approval": {**HUMAN, "item_id": item}})


@pytest.mark.parametrize("item", [5, 1.5, True, ["AP-1"], {"a": 1}])
def test_item_id_of_another_type_is_refused_on_pending(item: Any) -> None:
    store = ActionStore()
    store.create(_record())
    _refuse(store, "simulated", "pending_approval", {"approval": {"item_id": item}})


@pytest.mark.parametrize("field", ["decided_by", "decided_at"])
@pytest.mark.parametrize("value", [5, True, [], {}])
def test_decider_and_time_of_another_type_are_refused(field: str, value: Any) -> None:
    _refuse(_pending(), "pending_approval", "approved", {"approval": {**HUMAN, field: value}})


def test_extra_approval_keys_refused_on_simulated_exits() -> None:
    store = _auto()
    _refuse(store, "simulated", "pending_approval", {"approval": {**PENDING, "note": "x"}})
    _refuse(store, "simulated", "approved", {"approval": {**AUTO, "note": "x"}})


def test_extra_approval_keys_refused_on_pending_exits() -> None:
    pending = _pending()
    _refuse(pending, "pending_approval", "approved", {"approval": {**HUMAN, "note": "x"}})
    _refuse(pending, "pending_approval", "denied", {"approval": {**REJECTED, "note": "x"}})


def test_extra_approval_keys_refused_on_approved_exits() -> None:
    approved = _auto()
    approved.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    _refuse(approved, "approved", "executing", {"approval": dict(AUTO), "execution": dict(EXEC)})
    _refuse(approved, "approved", "expired", {"approval": {**AUTO, "note": "x"}})


def test_gate_set_at_create_then_changed_or_resent() -> None:
    store = ActionStore()
    store.create(_record(gate=GATE))
    _refuse(store, "simulated", "approved", {"gate": AUTO_GATE, "approval": dict(AUTO)})
    _refuse(store, "simulated", "approved", {"gate": {**GATE, "mode": "off"}, "approval": dict(AUTO)})
    # equal re-send is not a change, but a gate that needs approval still refuses auto_by_policy (G2)
    _refuse(store, "simulated", "approved", {"gate": dict(GATE), "approval": dict(AUTO)}, InvalidRecord)
    out = store.transition("A1", "simulated", "pending_approval", {"gate": dict(GATE), "approval": dict(PENDING)})
    assert out["gate"] == GATE


@pytest.mark.parametrize("attempts", [True, 2.5, "3", -1, None, [3], {"n": 3}, 1])
def test_execution_attempts_variants_that_must_be_refused(attempts: Any) -> None:
    _refuse(_executing(), "executing", "executed", {"execution": {**EXEC, "attempts": attempts}})


@pytest.mark.parametrize("attempts", [2, 3, 10**18])
def test_execution_attempts_that_may_grow_or_stay(attempts: int) -> None:
    out = _executing().transition("A1", "executing", "executed", {"execution": {**EXEC, "attempts": attempts}})
    assert out["execution"]["attempts"] == attempts


def test_execution_attempts_as_float_equal_to_int_does_not_replace_it() -> None:
    store = _executing()
    before = _dump(store)
    try:
        store.transition("A1", "executing", "executed", {"execution": {**EXEC, "attempts": 3.0}})
    except InvalidRecord:
        assert _dump(store) == before


@pytest.mark.parametrize("replacement", [None, [], "x", 5, True])
def test_execution_cannot_be_replaced_by_a_non_object(replacement: Any) -> None:
    _refuse(_executing(), "executing", "executed", {"execution": replacement})


@pytest.mark.parametrize("replacement", [None, [], "x", 5, True])
def test_verification_cannot_be_replaced_by_a_non_object(replacement: Any) -> None:
    store = _executing()
    store.transition("A1", "executing", "executed", {"execution": dict(EXEC)})
    _inject(store, verification=dict(VERIFY))
    _refuse(store, "executed", "verified", {"verification": replacement})


def test_nested_object_inside_execution_cannot_be_mutated_or_dropped() -> None:
    store = _executing()
    for refs in ({"q": {"id": "Q2"}}, {}, {"q": {"id": "Q1"}, "r": 1}, "x"):
        _refuse(store, "executing", "executed", {"execution": {**EXEC, "erp_refs": refs}})
    dropped = {k: v for k, v in EXEC.items() if k != "erp_refs"}
    _refuse(store, "executing", "executed", {"execution": dropped})


def test_verification_nested_or_dropped_keys_are_refused() -> None:
    store = _executing()
    store.transition("A1", "executing", "executed", {"execution": dict(EXEC)})
    _inject(store, verification=dict(VERIFY))
    _refuse(store, "executed", "failed", {"verification": {"passed": False}})
    _refuse(store, "executed", "failed", {"verification": {"detail": "read back"}})
    _refuse(store, "executed", "failed", {"verification": {**VERIFY, "passed": 1}})


def test_refused_transitions_write_no_history_row() -> None:
    store = _pending()
    rows = len(_dump(store)[1])
    for changes in (None, {"approval": {**HUMAN, "decided_by": None}}, {"approval": {**HUMAN, "note": "x"}}):
        with pytest.raises(InvalidRecord):
            store.transition("A1", "pending_approval", "approved", changes)
    assert len(_dump(store)[1]) == rows


def test_rejected_decision_injected_into_pending_cannot_be_flipped() -> None:
    # No API call leaves a decision in pending_approval any more, so inject one (immutability of
    # decision / decided_by / decided_at is otherwise unreachable and would be untested).
    store = _pending()
    _inject(store, approval={**REJECTED})
    _refuse(store, "pending_approval", "approved", {"approval": dict(HUMAN)})
    _refuse(store, "pending_approval", "approved", {"approval": {**HUMAN, "decided_by": "other"}})


def test_concurrent_approve_and_deny_exactly_one_wins_and_loser_leaves_nothing() -> None:
    store = _pending()
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def run(to: str, approval: dict[str, Any]) -> None:
        mine = ActionStore()
        barrier.wait()
        try:
            mine.transition("A1", "pending_approval", to, {"approval": approval})
            outcomes.append(to)
        except IllegalTransition:
            outcomes.append("lost")

    threads = [
        threading.Thread(target=run, args=("approved", dict(HUMAN))),
        threading.Thread(target=run, args=("denied", dict(REJECTED))),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) in (["approved", "lost"], ["denied", "lost"])
    winner = next(o for o in outcomes if o != "lost")
    assert store.get("A1")["state"] == winner
    assert store.get("A1")["approval"]["decision"] == ("approved" if winner == "approved" else "rejected")
    assert [(r[2], r[3]) for r in _dump(store)[1]] == [(None, "simulated"), ("simulated", "pending_approval"), ("pending_approval", winner)]


# ---- records stored before the change (legacy) ---------------------------------------------------
def test_legacy_record_is_readable_but_transitions_on_it_are_judged_afresh() -> None:
    store = _auto()
    store.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    _inject(store, approval={"decision": "approved", "note": "legacy"})  # approved, no decider, extra key
    assert store.get("A1")["approval"]["note"] == "legacy"  # reading is not blocked
    assert store.history("A1")
    # every write re-validates the whole record against the schema, so the extra key sticks
    # the record: even an expiry that writes nothing is refused (it cannot be silently repaired)
    _refuse(store, "approved", "expired", None)
    _refuse(store, "approved", "executing", {"execution": dict(EXEC)})


def test_legacy_approved_without_decider_can_still_execute_characterization() -> None:
    """Characterization, not a spec requirement: decision rules run only when entering a state."""
    store = _auto()
    store.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    _inject(store, approval={"decision": "approved"})
    out = store.transition("A1", "approved", "executing", {"execution": dict(EXEC)})
    assert out["state"] == "executing"
