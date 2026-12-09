"""Adversarial tester suite for XAIOS-94 (control-field write limits of the gateway store).

Independent of the developer's tests. All data lives in tmp_path.
"""

from __future__ import annotations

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
S_APPROVED = [("approved", {"approval": dict(HUMAN)})]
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


def _extra_for(to: str) -> dict[str, Any]:
    return {"approval": dict(HUMAN)} if to == "approved" else {}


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
    changes = {**_extra_for(to), field: dict(VALUE[field])}
    existing_approval = store.get("A1").get("approval")
    if _allowed(field, frm, to):
        try:
            store.transition("A1", frm, to, changes)
        except InvalidRecord as exc:
            # only the approval no-rewrite / decision rules may refuse an allowed field
            assert field == "approval" and existing_approval is not None, str(exc)
            assert _dump(store) == before
        else:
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
    changes = {**_extra_for(to), field: empty}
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
    store = ActionStore()
    store.create(_record())
    store.transition(
        "A1",
        "simulated",
        "pending_approval",
        {"approval": {"item_id": "AP-1", "decision": "rejected"}},
    )
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition(
            "A1",
            "pending_approval",
            "approved",
            {"approval": {"item_id": "AP-1", "decision": "approved"}},
        )
    with pytest.raises(InvalidRecord):
        store.transition("A1", "pending_approval", "approved", None)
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
        {"execution": {"erp_op": "o", "idempotency_key": "A1"}},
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
    out = store.transition(
        "A1", "failed", "compensated", {"execution": {**EXEC, "attempts": 2}}
    )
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
    assert len(_dump(store)[1]) == 3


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


# ---- spec gaps: these pass today and pin behaviour the spec does not forbid ---------------------
def test_gap_gate_set_at_create_can_be_overwritten_when_leaving_simulated() -> None:
    store = ActionStore()
    store.create(_record(gate=GATE))
    out = store.transition(
        "A1", "simulated", "approved", {"approval": dict(AUTO), "gate": GATE2}
    )
    assert out["gate"] == GATE2


def test_gap_approval_accepts_new_keys_after_decision() -> None:
    store = _store_at("pending_approval")
    out = store.transition(
        "A1", "pending_approval", "approved", {"approval": {**HUMAN, "note": "x"}}
    )
    assert out["approval"]["note"] == "x"


def test_gap_execution_not_frozen_once_written() -> None:
    store = _store_at("executing")
    out = store.transition(
        "A1",
        "executing",
        "executed",
        {"execution": {**EXEC, "idempotency_key": "OTHER"}},
    )
    assert out["execution"]["idempotency_key"] == "OTHER"


def test_gap_denied_accepts_approved_decision() -> None:
    store = _store_at("pending_approval")
    out = store.transition(
        "A1", "pending_approval", "denied", {"approval": dict(HUMAN)}
    )
    assert out["state"] == "denied" and out["approval"]["decision"] == "approved"


def test_gap_pending_approval_may_carry_an_approved_decision() -> None:
    store = ActionStore()
    store.create(_record())
    out = store.transition(
        "A1", "simulated", "pending_approval", {"approval": dict(HUMAN)}
    )
    assert out["approval"]["decision"] == "approved"


def test_gap_approved_with_only_decision_accepted() -> None:
    store = ActionStore()
    store.create(_record())
    out = store.transition(
        "A1", "simulated", "approved", {"approval": {"decision": "approved"}}
    )
    assert out["approval"] == {"decision": "approved"}
