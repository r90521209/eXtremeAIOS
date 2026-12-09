"""Independent adversarial tests of XAIOS-114 (store rules R1 to R6), written from the spec only."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.common import context
from aios.gateway.store import ActionStore, IllegalTransition, InvalidRecord
from test_gateway_simulate import env  # noqa: F401  (fixture: a real engine, to get a real simulate record)

START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC).isoformat()
GATE_OFF = {"mode": "off", "approval_required": False, "autonomy_level": 3}
GATE_REQ = {"mode": "required", "approval_required": True, "autonomy_level": 1}
AUTO = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": START}
HUMAN = {"item_id": "AP-1", "decided_by": "boss", "decision": "approved", "decided_at": START}
REJECT = {"item_id": "AP-1", "decided_by": "boss", "decision": "rejected", "decided_at": START}
KEY = {"idempotency_key": "A1"}
PASS = {"passed": True, "detail": "read back"}
FAIL = {"passed": False, "detail": "mismatch"}


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def _rec(action_id: str = "A1", **extra: Any) -> dict[str, Any]:
    return {
        "action_id": action_id, "tenant_id": "t-test", "case_id": "C-1", "step_item_id": "S-1",
        "action_type": "quote.issue", "actor": "a", "state": "simulated", "payload": {"x": 1},
        "payload_hash": "h", "created_at": START, "policy_version": "v1", **extra,
    }


def _dump(store: ActionStore) -> tuple[list, list]:
    db = sqlite3.connect(store.path)
    try:
        return (db.execute("SELECT * FROM action_requests").fetchall(),
                db.execute("SELECT * FROM state_history ORDER BY seq").fetchall())
    finally:
        db.close()


_TO_APPROVED = ("simulated", "approved", {"approval": AUTO})
_TO_EXECUTING = ("approved", "executing", {"execution": dict(KEY)})
PATHS: dict[str, list[tuple[str, str, dict[str, Any] | None]]] = {
    "simulated": [],
    "approved": [_TO_APPROVED],
    "executing": [_TO_APPROVED, _TO_EXECUTING],
    "executed": [_TO_APPROVED, _TO_EXECUTING, ("executing", "executed", {"execution": {**KEY, "erp_refs": {"q": "Q1"}}})],
    "failed": [_TO_APPROVED, _TO_EXECUTING, ("executing", "failed", None)],
    "failed_after_exec": [_TO_APPROVED, _TO_EXECUTING, ("executing", "executed", {"execution": dict(KEY)}),
                          ("executed", "failed", {"verification": dict(FAIL)})],
}


def _at(state: str) -> ActionStore:
    store = ActionStore()
    store.create(_rec(gate=dict(GATE_OFF)))
    for src, dst, ch in PATHS[state]:
        store.transition("A1", src, dst, ch)
    return store


def _refuse(store: ActionStore, src: str, dst: str, changes: Any, message: str | None = None, exact: bool = False) -> None:
    before = _dump(store)
    with pytest.raises(InvalidRecord) as info:
        store.transition("A1", src, dst, changes)
    if message is not None:
        assert (str(info.value) == message) if exact else (message in str(info.value))
    assert _dump(store) == before


# ---- error messages equal the spec text (exact) ------------------------------------------------
@pytest.mark.parametrize(
    ("state", "src", "dst", "changes", "message"),
    [
        ("executed", "executed", "verified", {"verification": dict(FAIL)}, "verified needs verification.passed true"),
        ("executed", "executed", "failed", {"verification": dict(PASS)}, "executed -> failed needs verification.passed false"),
        ("executing", "executing", "failed", {"verification": {"passed": False}}, "executing -> failed cannot carry verification"),
        ("approved", "approved", "executing", {"execution": {"idempotency_key": "OTHER"}},
         "execution.idempotency_key must equal action_id"),
        ("approved", "approved", "executing", {"execution": {"erp_op": "x", "attempts": 1}},
         "executing needs execution.idempotency_key"),
        ("approved", "approved", "executing", None, "executing needs execution.idempotency_key"),
    ],
)
def test_messages_are_exactly_the_spec_text(state, src, dst, changes, message) -> None:
    _refuse(_at(state), src, dst, changes, message, exact=True)


# ---- R1 / R2: bool vs int vs string, null, non-object, wrong detail type -----------------------
@pytest.mark.parametrize("passed", [1, 0, "true", "True", None, [], {}, "yes", 1.0])
def test_r1_only_boolean_true_verifies(passed: Any) -> None:
    _refuse(_at("executed"), "executed", "verified", {"verification": {"passed": passed, "detail": "d"}})


@pytest.mark.parametrize("verification", ["x", [], 5, True, {}, None, [{"passed": True}]])
def test_r1_non_object_or_empty_verification_is_refused(verification: Any) -> None:
    _refuse(_at("executed"), "executed", "verified", {"verification": verification})


@pytest.mark.parametrize("passed", [1, 0, "false", "", None, [], True, 0.0])
def test_r2_only_boolean_false_fails_after_execution(passed: Any) -> None:
    _refuse(_at("executed"), "executed", "failed", {"verification": {"passed": passed, "detail": "d"}})


@pytest.mark.parametrize("verification", ["x", [], 0, False, {}, None])
def test_r2_non_object_or_empty_verification_is_refused(verification: Any) -> None:
    _refuse(_at("executed"), "executed", "failed", {"verification": verification})


@pytest.mark.parametrize("target", ["verified", "failed"])
@pytest.mark.parametrize("detail", [1, True, None, ["x"], {"a": 1}])
def test_verification_detail_must_be_a_string(target: str, detail: Any) -> None:
    passed = target == "verified"
    _refuse(_at("executed"), "executed", target, {"verification": {"passed": passed, "detail": detail}})


def test_verification_without_detail_is_accepted() -> None:
    out = _at("executed").transition("A1", "executed", "verified", {"verification": {"passed": True}})
    assert out["state"] == "verified"


# ---- R3 ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("verification", [{}, {"passed": False}, {"passed": True}, {"detail": "x"}, "x", []])
def test_r3_any_verification_object_on_executing_failed_is_refused(verification: Any) -> None:
    _refuse(_at("executing"), "executing", "failed", {"execution": dict(KEY), "verification": verification})


def test_r3_null_verification_never_becomes_a_recorded_verification() -> None:
    """Spec: after the merge verification must be absent or null. The closed schema types it as an
    object, so null is refused there; either way no verification result is recorded."""
    store = _at("executing")
    before = _dump(store)
    try:
        out = store.transition("A1", "executing", "failed", {"verification": None})
    except InvalidRecord:
        assert _dump(store) == before
    else:
        assert out.get("verification") is None


@pytest.mark.parametrize("changes", [None, {}, {"execution": {"idempotency_key": "A1", "attempts": 2}}])
def test_r3_absent_verification_succeeds(changes: Any) -> None:
    assert _at("executing").transition("A1", "executing", "failed", changes)["state"] == "failed"


# ---- R4 ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("key", [1, 0, True, "", " ", "a1", "A1 ", " A1", "A1\n", "A", "A11", ["A1"], {"k": "A1"}, None])
def test_r4_only_the_exact_action_id_is_a_key_on_executing(key: Any) -> None:
    _refuse(_at("approved"), "approved", "executing", {"execution": {"idempotency_key": key}})


@pytest.mark.parametrize("key", ["", " A1", "a1", 1, None])
@pytest.mark.parametrize(
    ("state", "src", "dst"),
    [("executing", "executing", "executed"), ("executing", "executing", "failed"),
     ("executed", "executed", "failed"), ("failed_after_exec", "failed", "compensated"),
     ("failed", "failed", "compensated")],
)
def test_r4_a_wrong_key_is_refused_on_every_later_execution_write(key: Any, state: str, src: str, dst: str) -> None:
    changes: dict[str, Any] = {"execution": {"idempotency_key": key}}
    if (src, dst) == ("executed", "failed"):
        changes["verification"] = dict(FAIL)
    _refuse(_at(state), src, dst, changes)


def test_r4_key_is_checked_against_the_record_not_a_constant() -> None:
    store = ActionStore()
    store.create(_rec("A2", gate=dict(GATE_OFF)))
    store.transition("A2", "simulated", "approved", {"approval": AUTO})
    with pytest.raises(InvalidRecord, match="must equal action_id"):
        store.transition("A2", "approved", "executing", {"execution": {"idempotency_key": "A1"}})
    out = store.transition("A2", "approved", "executing", {"execution": {"idempotency_key": "A2"}})
    assert out["execution"]["idempotency_key"] == "A2"


def test_r4_compensated_keeps_the_key() -> None:
    out = _at("failed").transition("A1", "failed", "compensated", {"execution": {**KEY, "attempts": 2}})
    assert out["execution"]["idempotency_key"] == "A1"


# ---- R5 ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "changes",
    [None, {}, {"execution": None}, {"execution": {}}, {"execution": {"idempotency_key": None}},
     {"execution": {"erp_op": "x"}}, {"execution": "x"}, {"execution": []}],
)
def test_r5_executing_needs_a_key_in_every_missing_shape(changes: Any) -> None:
    _refuse(_at("approved"), "approved", "executing", changes)


def test_r5_message_when_execution_is_missing_or_lacks_the_key() -> None:
    store = _at("approved")
    for changes in (None, {"execution": {"attempts": 1}}):
        _refuse(store, "approved", "executing", changes, "executing needs execution.idempotency_key", exact=True)


# ---- erp_refs / attempts / freeze interplay ----------------------------------------------------
@pytest.mark.parametrize("refs", ["Q1", ["Q1"], 1, None, True])
def test_erp_refs_must_be_an_object(refs: Any) -> None:
    _refuse(_at("executing"), "executing", "executed", {"execution": {**KEY, "erp_refs": refs}})


@pytest.mark.parametrize("attempts", ["1", True, None, [1], 1.5])
def test_attempts_must_be_an_integer(attempts: Any) -> None:
    _refuse(_at("approved"), "approved", "executing", {"execution": {**KEY, "attempts": attempts}})


def test_attempts_may_grow_but_not_shrink_and_key_stays_frozen() -> None:
    store = ActionStore()
    store.create(_rec(gate=dict(GATE_OFF)))
    store.transition("A1", "simulated", "approved", {"approval": AUTO})
    store.transition("A1", "approved", "executing", {"execution": {**KEY, "attempts": 2}})
    _refuse(store, "executing", "executed", {"execution": {**KEY, "attempts": 1}}, "attempts cannot decrease")
    _refuse(store, "executing", "executed", {"execution": {"attempts": 3}}, "idempotency_key is already set")
    assert store.transition("A1", "executing", "executed", {"execution": {**KEY, "attempts": 3}})["execution"]["attempts"] == 3


# ---- R6 at every transition into every state ---------------------------------------------------
# (field, source, target, store-builder name)
CLOSED = [
    ("gate", "simulated", "approved", "simulated"), ("gate", "simulated", "pending_approval", "simulated"),
    ("approval", "simulated", "approved", "simulated"), ("approval", "simulated", "pending_approval", "simulated"),
    ("approval", "pending_approval", "approved", "pending"), ("approval", "pending_approval", "denied", "pending"),
    ("execution", "approved", "executing", "approved"), ("execution", "executing", "executed", "executing"),
    ("execution", "executing", "failed", "executing"), ("execution", "executed", "failed", "executed"),
    ("execution", "failed", "compensated", "failed"),
    ("verification", "executed", "verified", "executed"), ("verification", "executed", "failed", "executed"),
]


def _pending_store() -> ActionStore:
    store = ActionStore()
    store.create(_rec(gate=dict(GATE_REQ)))
    store.transition("A1", "simulated", "pending_approval", {"approval": {"item_id": "AP-1"}})
    return store


def _closed_store(at: str, dst: str) -> ActionStore:
    if at == "pending":
        return _pending_store()
    if at == "simulated":
        store = ActionStore()
        store.create(_rec())  # no gate yet, so the transition itself writes it
        return store
    return _at(at)


@pytest.mark.parametrize(("field", "src", "dst", "at"), CLOSED)
def test_r6_unknown_key_is_refused_wherever_the_object_may_be_written(field, src, dst, at) -> None:
    store = _closed_store(at, dst)
    changes: dict[str, Any] = {}
    if field == "gate":
        value = dict(GATE_REQ if dst == "pending_approval" else GATE_OFF)
        changes = {"approval": dict(AUTO) if dst == "approved" else {"item_id": "AP-1"}}
    elif field == "approval":
        if at == "simulated":
            value = dict(AUTO) if dst == "approved" else {"item_id": "AP-1"}
            changes = {"gate": dict(GATE_OFF if dst == "approved" else GATE_REQ)}
        else:
            value = dict(HUMAN if dst == "approved" else REJECT)
    elif field == "execution":
        value = {**(store.get("A1").get("execution") or {}), **KEY}
        if (src, dst) == ("executed", "failed"):
            changes = {"verification": dict(FAIL)}
    else:
        value = dict(PASS if dst == "verified" else FAIL)
    changes[field] = {**value, "note": "n"}
    _refuse(store, src, dst, changes, "Additional properties are not allowed ('note' was unexpected)")
    changes[field] = value
    assert store.transition("A1", src, dst, changes)["state"] == dst  # the same write without the key is legal


def test_r6_create_with_unknown_gate_key_is_refused_and_stores_nothing() -> None:
    store = ActionStore()
    with pytest.raises(InvalidRecord, match="Additional properties are not allowed"):
        store.create(_rec(gate={**GATE_OFF, "note": "n"}))
    assert _dump(store) == ([], [])
    store.create(_rec(gate={"approval_required": True}))  # the fallback gate stays legal
    store.create(_rec("A2", gate={**GATE_OFF, "approver_role": "sales_manager", "matched_clauses": []}))


@pytest.mark.parametrize("gate", [{"mode": "bogus"}, {"approval_required": "yes"}, {"autonomy_level": "3"},
                                  {"matched_clauses": {}}, {"approver_role": 7}])
def test_gate_value_types_are_still_checked(gate: dict[str, Any]) -> None:
    with pytest.raises(InvalidRecord):
        ActionStore().create(_rec(gate=gate))


# ---- legacy records that already hold unknown keys ---------------------------------------------
def test_legacy_record_with_unknown_keys_reads_fine_and_every_later_transition_fails_safe() -> None:
    store = _at("executing")
    db = sqlite3.connect(store.path)
    record = json.loads(db.execute("SELECT record FROM action_requests").fetchone()[0])
    record["execution"]["note"] = "legacy"
    db.execute("UPDATE action_requests SET record = ?", (json.dumps(record),))
    db.commit()
    db.close()
    assert store.get("A1")["execution"]["note"] == "legacy"
    before = _dump(store)
    for dst, changes in (("executed", {"execution": {**KEY, "note": "legacy"}}), ("failed", None)):
        with pytest.raises(InvalidRecord):
            store.transition("A1", "executing", dst, changes)
        assert _dump(store) == before


# ---- concurrency -------------------------------------------------------------------------------
def test_two_concurrent_transitions_exactly_one_wins() -> None:
    store = _at("approved")
    results: list[str] = []
    barrier = threading.Barrier(2)

    def go(changes: dict[str, Any] | None, dst: str) -> None:
        barrier.wait(timeout=30)
        try:
            ActionStore().transition("A1", "approved", dst, changes)
            results.append(dst)
        except IllegalTransition:
            results.append("lost")

    threads = [threading.Thread(target=go, args=({"execution": dict(KEY)}, "executing")),
               threading.Thread(target=go, args=(None, "expired"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(results) in (["executing", "lost"], ["expired", "lost"])
    assert len(_dump(store)[1]) == 3  # create, simulated -> approved, exactly one more


def test_two_concurrent_executing_with_a_wrong_key_never_stores_it() -> None:
    store = _at("approved")
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def go(key: str) -> None:
        barrier.wait(timeout=30)
        try:
            ActionStore().transition("A1", "approved", "executing", {"execution": {"idempotency_key": key}})
            outcomes.append("ok:" + key)
        except (InvalidRecord, IllegalTransition):
            outcomes.append("refused")

    threads = [threading.Thread(target=go, args=(k,)) for k in ("A1", "EVIL")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(outcomes) == ["ok:A1", "refused"]
    assert store.get("A1")["execution"]["idempotency_key"] == "A1"


# ---- legal paths, each asserted with history ---------------------------------------------------
def _run(steps: list[tuple[str, str, dict[str, Any] | None]], gate: dict[str, Any]) -> ActionStore:
    store = ActionStore()
    store.create(_rec(gate=dict(gate)))
    for src, dst, ch in steps:
        assert store.transition("A1", src, dst, ch)["state"] == dst
    return store


def _chain(store: ActionStore) -> list[str]:
    return [row[3] for row in _dump(store)[1]]


EXEC_FULL = [("approved", "executing", {"execution": {"erp_op": "create_quote", **KEY, "attempts": 1}}),
             ("executing", "executed",
              {"execution": {"erp_op": "create_quote", **KEY, "attempts": 1, "erp_refs": {"q": "Q"}}})]


def test_legal_path_auto_to_verified() -> None:
    s = _run([_TO_APPROVED, *EXEC_FULL, ("executed", "verified", {"verification": dict(PASS)})], GATE_OFF)
    assert _chain(s) == ["simulated", "approved", "executing", "executed", "verified"]


def test_legal_path_human_to_verified() -> None:
    s = _run([("simulated", "pending_approval", {"approval": {"item_id": "AP-1"}}),
              ("pending_approval", "approved", {"approval": dict(HUMAN)}), *EXEC_FULL,
              ("executed", "verified", {"verification": dict(PASS)})], GATE_REQ)
    assert _chain(s) == ["simulated", "pending_approval", "approved", "executing", "executed", "verified"]


@pytest.mark.parametrize("attempts", [None, 2])
def test_legal_path_executing_failed_then_compensated(attempts) -> None:
    failed = None if attempts is None else {"execution": {**KEY, "attempts": attempts}}
    added = {**KEY, "erp_refs": {"c": "1"}, **({} if attempts is None else {"attempts": attempts})}
    s = _run([_TO_APPROVED, _TO_EXECUTING, ("executing", "failed", failed),
              ("failed", "compensated", {"execution": added})], GATE_OFF)
    assert _chain(s)[-2:] == ["failed", "compensated"]


def test_legal_path_executed_failed_then_compensated() -> None:
    s = _run([_TO_APPROVED, *EXEC_FULL, ("executed", "failed", {"verification": dict(FAIL)}),
              ("failed", "compensated", None)], GATE_OFF)
    assert _chain(s)[-3:] == ["executed", "failed", "compensated"]


@pytest.mark.parametrize("via", ["simulated", "pending_approval", "approved"])
def test_legal_expiry_from_each_state(via: str) -> None:
    steps: list[tuple[str, str, dict[str, Any] | None]] = {
        "simulated": [],
        "pending_approval": [("simulated", "pending_approval", {"approval": {"item_id": "AP-1"}})],
        "approved": [_TO_APPROVED],
    }[via]
    s = _run(steps, GATE_REQ if via == "pending_approval" else GATE_OFF)
    assert s.transition("A1", via, "expired", None)["state"] == "expired"


def test_legal_denied() -> None:
    s = _run([("simulated", "pending_approval", {"approval": {"item_id": "AP-1"}}),
              ("pending_approval", "denied", {"approval": dict(REJECT)})], GATE_REQ)
    assert _chain(s)[-1] == "denied"


# ---- a real simulate_action record passes the closed gate schema through the whole path --------
def test_real_simulate_record_flows_through_the_store(env) -> None:  # noqa: F811
    result = env.simulate()
    store = env.gateway.store
    aid = result["action_id"]
    gate = env.records()[0]["gate"]
    assert set(gate) == {"mode", "approval_required", "approver_role", "matched_clauses", "autonomy_level"}
    store.transition(aid, "simulated", "approved", {"approval": dict(AUTO)})
    store.transition(aid, "approved", "executing", {"execution": {"idempotency_key": aid}})
    store.transition(aid, "executing", "executed", {"execution": {"idempotency_key": aid, "erp_refs": {"q": "1"}}})
    assert store.transition(aid, "executed", "verified", {"verification": dict(PASS)})["state"] == "verified"


def test_real_simulate_record_needing_approval_has_a_full_gate_and_passes(env) -> None:  # noqa: F811
    env.double.derived = {"amount_twd": Decimal(2000000), "discount_pct": Decimal(25), "margin_pct": Decimal(30)}
    result = env.simulate()
    assert result["approval_required"] is True
    gate = env.records()[0]["gate"]
    assert gate["matched_clauses"] and gate["approver_role"]
    aid = result["action_id"]
    out = env.gateway.store.transition(aid, "simulated", "pending_approval", {"approval": {"item_id": "AP-9"}})
    assert out["gate"] == gate
    approved = env.gateway.store.transition(aid, "pending_approval", "approved", {"approval": {**HUMAN, "item_id": "AP-9"}})
    assert approved["state"] == "approved"
