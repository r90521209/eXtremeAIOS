"""Adversarial tester suite for XAIOS-94 (control-field write limits of the gateway store).

Independent of the developer's tests. All data lives in tmp_path.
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
from aios.gateway.store import (
    TRANSITIONS,
    ActionStore,
    ActionStoreError,
    IllegalTransition,
    InvalidRecord,
)

START = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
GATE = {"mode": "required", "approval_required": True, "autonomy_level": 2}
GATE2 = {"mode": "off", "approval_required": False, "autonomy_level": 3}
HUMAN = {
    "item_id": "AP-1",
    "decided_by": "boss",
    "decision": "approved",
    "decided_at": START.isoformat(),
}
AUTO = {
    "item_id": None,
    "decided_by": "policy",
    "decision": "auto_by_policy",
    "decided_at": START.isoformat(),
}
EXEC = {"erp_op": "create_quote", "idempotency_key": "A1", "attempts": 1}
VERIFY = {"passed": True, "detail": "read back"}
FAIL_VERIFY = {"passed": False, "detail": "mismatch"}
VALUE = {"gate": GATE2, "approval": HUMAN, "execution": EXEC, "verification": VERIFY}


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def _record(action_id: str = "A1", **extra: Any) -> dict[str, Any]:
    record = {
        "action_id": action_id,
        "tenant_id": "t-test",
        "case_id": "C-1",
        "step_item_id": "S-1",
        "action_type": "quote.issue",
        "actor": "o2c-sales",
        "state": "simulated",
        "payload": {"customer_id": "CU-1"},
        "payload_hash": "hash-1",
        "created_at": START.isoformat(),
        "policy_version": "v1",
    }
    record.update(extra)
    return record


def _dump(store: ActionStore) -> tuple[list, list]:
    db = sqlite3.connect(store.path)
    try:
        return (
            db.execute("SELECT * FROM action_requests ORDER BY action_id").fetchall(),
            db.execute("SELECT * FROM state_history ORDER BY seq").fetchall(),
        )
    finally:
        db.close()


S_PENDING = [("pending_approval", {"approval": {"item_id": "AP-1"}})]
# A human approval goes through pending_approval (XAIOS-108); simulated -> approved is automatic only.
S_APPROVED = [*S_PENDING, ("approved", {"approval": dict(HUMAN)})]
S_EXECUTING = [*S_APPROVED, ("executing", {"execution": dict(EXEC)})]
S_EXECUTED = [
    *S_EXECUTING,
    ("executed", {"execution": {**EXEC, "erp_refs": {"q": "Q1"}}}),
]
S_FAILED = [*S_EXECUTING, ("failed", None)]
PATHS: dict[str, list] = {
    "simulated": [],
    "pending_approval": S_PENDING,
    "approved": S_APPROVED,
    "executing": S_EXECUTING,
    "executed": S_EXECUTED,
    "failed": S_FAILED,
}


def _store_at(state: str) -> ActionStore:
    store = ActionStore()
    store.create(_record())
    cur = "simulated"
    for target, changes in PATHS[state]:
        store.transition("A1", cur, target, changes)
        cur = target
    return store


def _allowed(field: str, frm: str, to: str) -> bool:
    if field == "gate":
        return frm == "simulated" and to in {"approved", "pending_approval"}
    return (
        to
        in {
            "approval": {"pending_approval", "approved", "denied"},
            "execution": {"executing", "executed", "failed", "compensated"},
            "verification": {"verified", "failed"},
        }[field]
    )


PAIRS = [(f, t) for f, ts in TRANSITIONS.items() for t in sorted(ts)]


REJECTED = {**HUMAN, "decision": "rejected"}
EXTRA: dict[tuple[str, str], dict[str, Any]] = {
    ("simulated", "approved"): {"approval": dict(AUTO), "gate": GATE2},
    ("simulated", "pending_approval"): {"approval": {"item_id": "AP-1"}},
    ("pending_approval", "approved"): {"approval": dict(HUMAN)},
    ("pending_approval", "denied"): {"approval": dict(REJECTED)},
    # XAIOS-114: a failure after execution carries a verification that says it failed.
    ("executed", "failed"): {"verification": dict(FAIL_VERIFY)},
}


def _extra_for(frm: str, to: str) -> dict[str, Any]:
    """What the legal path of this transition carries (XAIOS-108: human approval only via pending)."""
    return {k: dict(v) for k, v in EXTRA.get((frm, to), {}).items()}


def _value(store: ActionStore, field: str, frm: str, to: str) -> dict[str, Any]:
    """A value for ``field`` that is legal on this transition: it keeps what is already written."""
    if field == "approval" and "approval" in EXTRA.get((frm, to), {}):
        return dict(EXTRA[(frm, to)]["approval"])
    value = dict(VALUE[field])
    if field == "verification" and (frm, to) == ("executed", "failed"):
        value = dict(FAIL_VERIFY)
    if field in ("execution", "verification"):
        value = {**(store.get("A1").get(field) or {}), **value}
    return value


# ---- create ----------------------------------------------------------------------------------
@pytest.mark.parametrize("field", ["approval", "execution", "verification"])
@pytest.mark.parametrize("value", [{}, None, {"decision": "approved"}, "x", []])
@pytest.mark.parametrize("state", ["simulated", "rejected"])
def test_create_refuses_any_prefill_even_empty_or_null(
    field: str, value: Any, state: str
) -> None:
    store = ActionStore()
    with pytest.raises(ActionStoreError):
        store.create(_record(state=state, **{field: value}))
    assert _dump(store) == ([], [])


def test_create_with_gate_still_works() -> None:
    store = ActionStore()
    store.create(_record(gate=GATE))
    assert store.get("A1")["gate"] == GATE


def test_create_prefill_rejected_leaves_existing_untouched() -> None:
    store = ActionStore()
    store.create(_record())
    before = _dump(store)
    with pytest.raises(ActionStoreError):
        store.create(_record(approval=dict(HUMAN)))
    assert _dump(store) == before


# ---- matrix: every transition pair x every control field --------------------------------------
@pytest.mark.parametrize("field", ["gate", "approval", "execution", "verification"])
@pytest.mark.parametrize(("frm", "to"), PAIRS)
def test_matrix_field_write(field: str, frm: str, to: str) -> None:
    store = _store_at(frm)
    before = _dump(store)
    changes = {**_extra_for(frm, to), field: _value(store, field, frm, to)}
    if (field, frm, to) == ("verification", "executing", "failed"):
        # allowed by the field matrix, but an unfinished execution has no read-back (XAIOS-114 R3)
        with pytest.raises(InvalidRecord, match="executing -> failed cannot carry verification"):
            store.transition("A1", frm, to, changes)
        assert _dump(store) == before
    elif _allowed(field, frm, to):
        # every allowed combination carries a legal value (_extra_for/_value), so it must succeed
        store.transition("A1", frm, to, changes)
        assert store.get("A1")["state"] == to
        assert len(_dump(store)[1]) == len(before[1]) + 1
    else:
        with pytest.raises(InvalidRecord):
            store.transition("A1", frm, to, changes)
        assert _dump(store) == before


@pytest.mark.parametrize("field", ["gate", "approval", "execution", "verification"])
@pytest.mark.parametrize(("frm", "to"), PAIRS)
@pytest.mark.parametrize("empty", [None, {}])
def test_matrix_forbidden_field_refused_even_if_null_or_empty(
    field: str, frm: str, to: str, empty: Any
) -> None:
    if _allowed(field, frm, to):
        pytest.skip("allowed combination")
    store = _store_at(frm)
    before = _dump(store)
    changes = {**_extra_for(frm, to), field: empty}
    with pytest.raises(InvalidRecord):
        store.transition("A1", frm, to, changes)
    assert _dump(store) == before


# ---- approval immutability, key by key ----------------------------------------------------------
KEYS = ["item_id", "decided_by", "decision", "decided_at"]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("how", ["change", "null", "omit"])
@pytest.mark.parametrize("to", ["executing", "expired"])
def test_approved_decision_keys_cannot_change_clear_or_drop(
    key: str, how: str, to: str
) -> None:
    store = _store_at("approved")
    before = _dump(store)
    new = dict(HUMAN)
    if how == "change":
        new[key] = "other" if key != "decision" else "auto_by_policy"
    elif how == "null":
        new[key] = None
    else:
        del new[key]
    changes: dict[str, Any] = {"approval": new}
    if to == "executing":
        changes["execution"] = dict(EXEC)
    with pytest.raises(InvalidRecord):
        store.transition("A1", "approved", to, changes)
    assert _dump(store) == before


@pytest.mark.parametrize("bad", [{}, None, "boss", [], 0, [HUMAN]])
def test_approval_replaced_by_non_equal_or_non_object_refused(bad: Any) -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1", "approved", "executing", {"approval": bad, "execution": dict(EXEC)}
        )
    assert _dump(store) == before


def test_pending_to_approved_fills_decision() -> None:
    store = _store_at("pending_approval")
    store.transition("A1", "pending_approval", "approved", {"approval": dict(HUMAN)})
    assert store.get("A1")["approval"] == HUMAN


@pytest.mark.parametrize("item", ["AP-2", None, ""])
def test_pending_to_approved_cannot_swap_or_null_item_id(item: Any) -> None:
    store = _store_at("pending_approval")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "pending_approval",
            "approved",
            {"approval": {**HUMAN, "item_id": item}},
        )
    assert _dump(store) == before


def test_pending_to_approved_dropping_item_id_key_refused() -> None:
    store = _store_at("pending_approval")
    before = _dump(store)
    new = {k: v for k, v in HUMAN.items() if k != "item_id"}
    with pytest.raises(InvalidRecord):
        store.transition("A1", "pending_approval", "approved", {"approval": new})
    assert _dump(store) == before


def test_pending_to_denied_cannot_swap_item_id() -> None:
    store = _store_at("pending_approval")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "pending_approval",
            "denied",
            {"approval": {"item_id": "AP-9", "decision": "rejected"}},
        )
    assert _dump(store) == before


def test_pending_to_denied_with_rejected_decision_ok() -> None:
    store = _store_at("pending_approval")
    rejected = {**HUMAN, "decision": "rejected"}
    store.transition("A1", "pending_approval", "denied", {"approval": rejected})
    assert store.get("A1")["state"] == "denied"


def test_odd_key_spellings_and_non_mutable_fields_do_not_bypass() -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "approved",
            "executing",
            {"approval": {**HUMAN, "decided_by": "evil"}, "execution": dict(EXEC)},
        )
    for name in (
        "Approval",
        "APPROVAL",
        "approval ",
        "approval.decision",
        "state",
        "payload",
        "updated_at",
    ):
        with pytest.raises(InvalidRecord):
            store.transition(
                "A1", "approved", "executing", {name: {"x": 1}, "execution": dict(EXEC)}
            )
    assert _dump(store) == before


def test_state_key_in_changes_cannot_skip_state() -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "approved",
            "executing",
            {"state": "verified", "execution": dict(EXEC)},
        )
    assert _dump(store) == before


def test_late_schema_failure_does_not_leave_partial_write() -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1", "approved", "executing", {"execution": {"attempts": "many"}}
        )
    assert _dump(store) == before


def test_allowed_field_plus_forbidden_field_is_all_or_nothing() -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "approved",
            "executing",
            {"execution": dict(EXEC), "verification": dict(VERIFY)},
        )
    assert _dump(store) == before
    assert store.get("A1")["state"] == "approved"


def test_late_decision_rejection_after_valid_gate_leaves_nothing() -> None:
    # the decision check runs after the change is merged: gate+bad approval must not persist
    store = _store_at("simulated")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "simulated",
            "approved",
            {"gate": GATE, "approval": {**HUMAN, "decision": "rejected"}},
        )
    assert _dump(store) == before


# ---- decision values ----------------------------------------------------------------------------
@pytest.mark.parametrize("frm", ["simulated", "pending_approval"])
@pytest.mark.parametrize(
    "decision",
    [
        None,
        "rejected",
        "APPROVED",
        "Approved",
        "",
        " approved",
        "approve",
        1,
        True,
        [],
        {},
        "pending",
    ],
)
def test_approved_refuses_bad_decision(frm: str, decision: Any) -> None:
    store = _store_at(frm)
    before = _dump(store)
    approval = {
        "item_id": "AP-1",
        "decided_by": "boss",
        "decided_at": START.isoformat(),
        "decision": decision,
    }
    with pytest.raises(InvalidRecord):
        store.transition("A1", frm, "approved", {"approval": approval})
    assert _dump(store) == before


@pytest.mark.parametrize("frm", ["simulated", "pending_approval"])
def test_approved_refuses_missing_decision_key_or_missing_approval(frm: str) -> None:
    store = _store_at(frm)
    before = _dump(store)
    no_decision = {
        "item_id": "AP-1",
        "decided_by": "boss",
        "decided_at": START.isoformat(),
    }
    for changes in (
        None,
        {},
        {"approval": {}},
        {"approval": no_decision},
        {"gate": GATE},
    ):
        with pytest.raises(InvalidRecord):
            store.transition("A1", frm, "approved", changes)
        assert _dump(store) == before


def test_rejected_decision_cannot_be_flipped_to_approved() -> None:
    # A rejected decision cannot even wait in pending_approval any more (G3); what remains is that
    # a pending request cannot be approved with a rejected or an incomplete decision.
    store = _store_at("pending_approval")
    before = _dump(store)
    incomplete = {"item_id": "AP-1", "decision": "approved"}
    for changes in ({"approval": dict(REJECTED)}, {"approval": incomplete}, None):
        with pytest.raises(InvalidRecord):
            store.transition("A1", "pending_approval", "approved", changes)
    assert _dump(store) == before


def test_auto_by_policy_from_simulated_ok() -> None:
    store = ActionStore()
    store.create(_record())
    out = store.transition(
        "A1", "simulated", "approved", {"approval": dict(AUTO), "gate": GATE2}
    )
    assert out["approval"]["decision"] == "auto_by_policy"


def test_decision_survives_later_transition_without_approval_key() -> None:
    store = _store_at("approved")
    store.transition("A1", "approved", "executing", {"execution": dict(EXEC)})
    assert store.get("A1")["approval"] == HUMAN


# ---- gate ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["approved", "executing", "executed"])
def test_gate_cannot_change_after_approval(path: str) -> None:
    store = _store_at(path)
    before = _dump(store)
    nxt = min(TRANSITIONS[path])
    changes: dict[str, Any] = {"gate": GATE2}
    if nxt == "executing":
        changes["execution"] = dict(EXEC)
    with pytest.raises(InvalidRecord):
        store.transition("A1", path, nxt, changes)
    assert _dump(store) == before


def test_gate_not_writable_from_pending_approval() -> None:
    store = _store_at("pending_approval")
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "pending_approval",
            "approved",
            {"approval": dict(HUMAN), "gate": GATE2},
        )
    assert _dump(store) == before


# ---- legal full paths ------------------------------------------------------------------------------
def test_full_human_path_with_history() -> None:
    store = ActionStore()
    store.create(_record())
    store.transition(
        "A1",
        "simulated",
        "pending_approval",
        {"gate": GATE, "approval": {"item_id": "AP-1"}},
    )
    store.transition("A1", "pending_approval", "approved", {"approval": dict(HUMAN)})
    store.transition(
        "A1",
        "approved",
        "executing",
        {"execution": {"erp_op": EXEC["erp_op"], "idempotency_key": "A1"}},
    )
    store.transition(
        "A1", "executing", "executed", {"execution": {**EXEC, "erp_refs": {"q": "Q1"}}}
    )
    out = store.transition("A1", "executed", "verified", {"verification": dict(VERIFY)})
    assert out["state"] == "verified"
    assert out["approval"] == HUMAN
    assert out["gate"] == GATE
    assert [h["to_state"] for h in store.history("A1")] == [
        "simulated",
        "pending_approval",
        "approved",
        "executing",
        "executed",
        "verified",
    ]


def test_full_auto_path() -> None:
    store = ActionStore()
    store.create(_record(gate=GATE2))
    store.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    store.transition("A1", "approved", "executing", {"execution": dict(EXEC)})
    store.transition("A1", "executing", "executed", None)
    out = store.transition("A1", "executed", "verified", {"verification": dict(VERIFY)})
    assert out["approval"]["decision"] == "auto_by_policy"


def test_failure_and_compensation_path() -> None:
    store = _store_at("executed")
    store.transition(
        "A1",
        "executed",
        "failed",
        {"verification": {"passed": False, "detail": "mismatch"}},
    )
    carried = {**store.get("A1")["execution"], "attempts": 2}
    out = store.transition("A1", "failed", "compensated", {"execution": carried})
    assert out["state"] == "compensated"


def test_failed_to_compensated_cannot_write_other_fields() -> None:
    store = _store_at("failed")
    before = _dump(store)
    for field in ("approval", "verification", "gate"):
        with pytest.raises(InvalidRecord):
            store.transition("A1", "failed", "compensated", {field: dict(VALUE[field])})
    assert _dump(store) == before


def test_denied_and_cancel_paths() -> None:
    store = _store_at("pending_approval")
    out = store.transition(
        "A1",
        "pending_approval",
        "denied",
        {"approval": {**HUMAN, "decision": "rejected"}},
    )
    assert out["state"] == "denied"
    with pytest.raises(IllegalTransition):
        store.transition("A1", "denied", "approved", {"approval": dict(HUMAN)})
    for field in ("execution", "verification", "gate"):
        s = ActionStore()
        s.create(_record("A3"))
        s.transition(
            "A3", "simulated", "pending_approval", {"approval": {"item_id": "AP-3"}}
        )
        b = _dump(s)
        with pytest.raises(InvalidRecord):
            s.transition(
                "A3", "pending_approval", "expired", {field: dict(VALUE[field])}
            )
        assert _dump(s) == b
        assert (
            s.transition("A3", "pending_approval", "expired", None)["state"]
            == "expired"
        )
        break


# ---- compare-and-set and concurrency --------------------------------------------------------------
def test_compare_and_set_wrong_from_state_is_illegal_transition() -> None:
    store = _store_at("approved")
    before = _dump(store)
    with pytest.raises(IllegalTransition):
        store.transition("A1", "simulated", "approved", {"approval": dict(HUMAN)})
    assert _dump(store) == before


def test_two_connections_race_exactly_one_wins() -> None:
    store = _store_at("approved")
    barrier = threading.Barrier(2)
    results: list[str] = []

    def run(to: str, changes: dict[str, Any] | None) -> None:
        s = ActionStore()
        barrier.wait()
        try:
            s.transition("A1", "approved", to, changes)
            results.append(to)
        except ActionStoreError as exc:
            results.append(type(exc).__name__)

    threads = [
        threading.Thread(target=run, args=("executing", {"execution": dict(EXEC)})),
        threading.Thread(target=run, args=("expired", None)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) in (
        ["IllegalTransition", "executing"],
        ["IllegalTransition", "expired"],
    )
    # simulated, pending_approval, approved (the legal human path) and exactly one winner
    assert len(_dump(store)[1]) == 4


def test_concurrent_decision_writers_cannot_both_set_approval() -> None:
    store = _store_at("pending_approval")
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def run(who: str) -> None:
        s = ActionStore()
        barrier.wait()
        try:
            s.transition(
                "A1",
                "pending_approval",
                "approved",
                {"approval": {**HUMAN, "decided_by": who}},
            )
            outcomes.append(who)
        except ActionStoreError:
            outcomes.append("refused")

    threads = [threading.Thread(target=run, args=(w,)) for w in ("alice", "bob")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(o == "refused" for o in outcomes) == [False, True]
    winner = next(o for o in outcomes if o != "refused")
    assert store.get("A1")["approval"]["decided_by"] == winner


# ---- fixed gaps (XAIOS-108): these used to pass and pin behaviour the spec did not forbid ---------
def test_gap_gate_set_at_create_can_be_overwritten_when_leaving_simulated() -> None:
    """Fixed gap (G6): the gate is set once; leaving simulated cannot overwrite it."""
    store = ActionStore()
    store.create(_record(gate=GATE))
    _refuse(
        store,
        "simulated",
        "approved",
        {"approval": dict(AUTO), "gate": GATE2},
        "gate is already set and cannot change",
    )


def test_gap_approval_accepts_new_keys_after_decision() -> None:
    """Fixed gap (G5): the approval object takes no keys the schema does not name."""
    _refuse(
        _store_at("pending_approval"),
        "pending_approval",
        "approved",
        {"approval": {**HUMAN, "note": "x"}},
        "Additional properties are not allowed",
    )


def test_gap_execution_not_frozen_once_written() -> None:
    """Fixed gap (G7): a written execution key cannot be changed."""
    _refuse(
        _store_at("executing"),
        "executing",
        "executed",
        {"execution": {**EXEC, "idempotency_key": "OTHER"}},
        r"execution\.idempotency_key is already set and cannot change",
    )


def test_gap_denied_accepts_approved_decision() -> None:
    """Fixed gap (G4): a denial must carry the decision 'rejected'."""
    _refuse(
        _store_at("pending_approval"),
        "pending_approval",
        "denied",
        {"approval": dict(HUMAN)},
        "denied needs approval.decision 'rejected'",
    )


def test_gap_pending_approval_may_carry_an_approved_decision() -> None:
    """Fixed gap (G3): pending_approval carries an item and no decision."""
    store = ActionStore()
    store.create(_record())
    _refuse(
        store,
        "simulated",
        "pending_approval",
        {"approval": dict(HUMAN)},
        "pending_approval cannot carry approval.decision",
    )


def test_gap_approved_with_only_decision_accepted() -> None:
    """Fixed gap (G1): approved needs a decider, a time and a legal decision."""
    store = ActionStore()
    store.create(_record(gate=AUTO_GATE))
    _refuse(
        store,
        "simulated",
        "approved",
        {"approval": {"decision": "approved"}},
        "approved needs approval.decided_by",
    )


# ---- XAIOS-108: rules G1 to G8 and the legal paths ------------------------------------------------
AUTO_GATE = {"mode": "off", "approval_required": False}


def _auto_store() -> ActionStore:
    store = ActionStore()
    store.create(_record(gate=AUTO_GATE))
    return store


def _refuse(store: ActionStore, frm: str, to: str, changes: Any, message: str) -> None:
    before = _dump(store)
    with pytest.raises(InvalidRecord, match=message):
        store.transition("A1", frm, to, changes)
    assert _dump(store) == before


@pytest.mark.parametrize(
    ("approval", "message"),
    [
        ({**AUTO, "decided_by": None}, "approved needs approval.decided_by"),
        ({**AUTO, "decided_at": None}, "approved needs approval.decided_at"),
        ({"decision": "auto_by_policy", "item_id": None}, "approved needs approval.decided_by"),
        ({**AUTO, "decision": "approved"}, "simulated -> approved needs approval.decision 'auto_by_policy'"),
        ({**AUTO, "item_id": "AP-1"}, "simulated -> approved needs approval.item_id null"),
    ],
)
def test_g1_simulated_to_approved_needs_decider_time_and_auto_by_policy(
    approval: dict[str, Any], message: str
) -> None:
    _refuse(_auto_store(), "simulated", "approved", {"approval": approval}, message)


def test_g1_pending_to_approved_without_changes_is_refused() -> None:
    store = _store_at("pending_approval")
    _refuse(store, "pending_approval", "approved", None, "approved needs approval.decided_by")


@pytest.mark.parametrize("item", ["AP-2", None])
def test_g1_human_approval_must_keep_the_item(item: str | None) -> None:
    _refuse(
        _store_at("pending_approval"),
        "pending_approval",
        "approved",
        {"approval": {**HUMAN, "item_id": item}},
        "approval.item_id is already set and cannot change",
    )


def test_g1_pending_to_approved_needs_an_item_even_if_pending_had_none() -> None:
    # No API call leaves pending_approval without an item (G3); a damaged record must still not pass.
    store = _store_at("pending_approval")
    _inject(store, "pending_approval", approval={})
    human = {k: v for k, v in HUMAN.items() if k != "item_id"}
    _refuse(store, "pending_approval", "approved", {"approval": human}, "pending_approval -> approved needs approval.item_id")


def test_g1_pending_to_approved_needs_decision_approved() -> None:
    _refuse(
        _store_at("pending_approval"),
        "pending_approval",
        "approved",
        {"approval": {**HUMAN, "decision": "auto_by_policy"}},
        "pending_approval -> approved needs approval.decision 'approved'",
    )


@pytest.mark.parametrize("gate", [GATE, None], ids=["approval-required", "no-gate"])
def test_g2_auto_by_policy_needs_a_gate_that_requires_no_approval(gate: dict[str, Any] | None) -> None:
    store = ActionStore()
    store.create(_record(**({} if gate is None else {"gate": gate})))
    _refuse(
        store,
        "simulated",
        "approved",
        {"approval": dict(AUTO)},
        "auto_by_policy needs gate.approval_required false",
    )


@pytest.mark.parametrize(
    ("approval", "message"),
    [
        (None, "pending_approval needs approval.item_id"),
        ({"item_id": None}, "pending_approval needs approval.item_id"),
        ({"item_id": "AP-1", "decision": "approved"}, "pending_approval cannot carry approval.decision"),
        ({"item_id": "AP-1", "decided_by": "boss"}, "pending_approval cannot carry approval.decided_by"),
        ({"item_id": "AP-1", "decided_at": START.isoformat()}, "pending_approval cannot carry approval.decided_at"),
    ],
)
def test_g3_pending_approval_needs_an_item_and_no_decision(approval: Any, message: str) -> None:
    store = ActionStore()
    store.create(_record())
    changes = None if approval is None else {"approval": approval}
    _refuse(store, "simulated", "pending_approval", changes, message)


@pytest.mark.parametrize(
    ("approval", "message"),
    [
        ({**REJECTED, "decided_by": None}, "denied needs approval.decided_by"),
        ({**REJECTED, "decided_at": None}, "denied needs approval.decided_at"),
        ({"item_id": "AP-1"}, "denied needs approval.decision 'rejected'"),
    ],
)
def test_g4_denied_needs_a_rejection_with_decider_and_time(approval: dict[str, Any], message: str) -> None:
    _refuse(_store_at("pending_approval"), "pending_approval", "denied", {"approval": approval}, message)


def test_g6_gate_may_be_carried_again_unchanged() -> None:
    changes = {"approval": dict(AUTO), "gate": dict(AUTO_GATE)}
    assert _auto_store().transition("A1", "simulated", "approved", changes)["gate"] == AUTO_GATE


def test_g6_gate_may_be_set_when_missing() -> None:
    store = ActionStore()
    store.create(_record())
    changes = {"approval": dict(AUTO), "gate": AUTO_GATE}
    assert store.transition("A1", "simulated", "approved", changes)["gate"] == AUTO_GATE


def test_g7_execution_attempts_only_grow_and_keys_may_be_added() -> None:
    store = _store_at("executing")
    _refuse(store, "executing", "failed", {"execution": {**EXEC, "attempts": 0}}, "execution.attempts cannot decrease")
    only_old = {"erp_op": EXEC["erp_op"], "idempotency_key": "A1"}
    _refuse(store, "executing", "failed", {"execution": only_old}, "execution.attempts cannot decrease")
    _refuse(store, "executing", "failed", {"execution": "x"}, "execution cannot be replaced by a non-object")
    grown = {**EXEC, "attempts": 3, "erp_refs": {"q": "Q1"}}
    assert store.transition("A1", "executing", "executed", {"execution": grown})["execution"] == grown


def _inject(store: ActionStore, state: str, **fields: Any) -> None:
    """Put a record into ``state`` with ``fields`` as no API call can (a verification before verified)."""
    db = sqlite3.connect(store.path)
    try:
        with db:
            record = json.loads(db.execute("SELECT record FROM action_requests").fetchone()[0])
            record.update(fields, state=state)
            db.execute("UPDATE action_requests SET state = ?, record = ?", (state, json.dumps(record)))
    finally:
        db.close()


@pytest.mark.parametrize(("key", "value"), [("passed", False), ("detail", "other")])
@pytest.mark.parametrize("to", ["verified", "failed"])
def test_g8_verification_is_frozen_once_written(key: str, value: Any, to: str) -> None:
    store = _store_at("executed")
    # XAIOS-114 R2: what is written before `failed` says passed false, before `verified` passed true
    base = dict(VERIFY if to == "verified" else FAIL_VERIFY)
    if key == "passed" and to == "failed":
        value = True  # the other value, so that it is a change
    _inject(store, "executed", verification=base)
    _refuse(
        store,
        "executed",
        to,
        {"verification": {**base, key: value}},
        rf"verification\.{key} is already set and cannot change",
    )
    _refuse(store, "executed", to, {"verification": "x"}, "verification cannot be replaced by a non-object")
    _refuse(store, "executed", to, {"verification": {"passed": base["passed"]}}, r"verification\.detail is already set")
    # XAIOS-114: the verification object is closed, so an added key is refused by the schema.
    _refuse(
        store,
        "executed",
        to,
        {"verification": {**base, "extra": "added"}},
        r"Additional properties are not allowed \('extra' was unexpected\)",
    )


def test_legal_paths_still_succeed_with_history() -> None:
    auto = _auto_store()
    auto.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    auto.transition("A1", "approved", "executing", {"execution": dict(EXEC)})
    auto.transition("A1", "executing", "executed", {"execution": {**EXEC, "erp_refs": {"q": "Q1"}}})
    assert auto.transition("A1", "executed", "verified", {"verification": dict(VERIFY)})["state"] == "verified"
    assert [h["to_state"] for h in auto.history("A1")] == [
        "simulated",
        "approved",
        "executing",
        "executed",
        "verified",
    ]


@pytest.mark.parametrize("state", ["simulated", "pending_approval", "approved"])
def test_expiry_writes_no_control_field_and_keeps_the_approval(state: str) -> None:
    store = _store_at(state)
    kept = store.get("A1").get("approval")
    out = store.transition("A1", state, "expired", None)
    assert out["state"] == "expired"
    assert out.get("approval") == kept


def test_failed_with_execution_then_compensated_adding_keys() -> None:
    store = _store_at("executing")
    failed = store.transition("A1", "executing", "failed", {"execution": {**EXEC, "attempts": 2}})
    out = store.transition("A1", "failed", "compensated", {"execution": {**failed["execution"], "erp_refs": {"q": "Q1"}}})
    assert out["state"] == "compensated"
    assert out["execution"]["erp_refs"] == {"q": "Q1"}


def test_compensation_cannot_add_a_key_outside_the_execution_list() -> None:
    # XAIOS-114 D3: a compensation is recorded as evidence and the compensated state, not in execution.
    store = _store_at("executing")
    failed = store.transition("A1", "executing", "failed", {"execution": {**EXEC, "attempts": 2}})
    before = _dump(store)
    with pytest.raises(InvalidRecord, match=r"Additional properties are not allowed \('compensation' was unexpected\)"):
        store.transition("A1", "failed", "compensated", {"execution": {**failed["execution"], "compensation": "x"}})
    assert _dump(store) == before
