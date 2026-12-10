"""Verification, idempotency key and closed control objects of the store (XAIOS-114, R1 to R6).

Every refusal must leave the record and the history as they were. Data lives in tmp_path.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aios.common import context
from aios.gateway.store import ActionStore, InvalidRecord

START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
AUTO_GATE = {"mode": "off", "approval_required": False, "autonomy_level": 3}
AUTO = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": START.isoformat()}
EXEC = {"erp_op": "create_quote", "idempotency_key": "A1", "attempts": 1}
PASSED = {"passed": True, "detail": "read back"}
FAILED = {"passed": False, "detail": "mismatch"}
KEY_MESSAGE = "execution.idempotency_key must equal action_id"
UNKNOWN = "Additional properties are not allowed ('note' was unexpected)"


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def _record(**extra: Any) -> dict[str, Any]:
    record = {
        "action_id": "A1",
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
            db.execute("SELECT * FROM action_requests").fetchall(),
            db.execute("SELECT * FROM state_history ORDER BY seq").fetchall(),
        )
    finally:
        db.close()


_KEY = {"execution": {"idempotency_key": "A1"}}
_STEPS: dict[str, list[tuple[str, str, dict[str, Any] | None]]] = {
    "approved": [],
    "executing": [("approved", "executing", _KEY)],
    "executed": [
        ("approved", "executing", _KEY),
        ("executing", "executed", {"execution": {"idempotency_key": "A1", "erp_refs": {"q": "Q1"}}}),
    ],
    "failed": [("approved", "executing", _KEY), ("executing", "failed", None)],
}


def _store_at(state: str) -> ActionStore:
    """A fresh store with A1 on the automatic path, moved on to ``state``."""
    store = ActionStore()
    store.create(_record(gate=dict(AUTO_GATE)))
    store.transition("A1", "simulated", "approved", {"approval": dict(AUTO)})
    for source, target, changes in _STEPS[state]:
        store.transition("A1", source, target, changes)
    return store


def _refused(store: ActionStore, source: str, target: str, changes: dict[str, Any] | None, message: str) -> None:
    before = _dump(store)
    with pytest.raises(InvalidRecord) as info:
        store.transition("A1", source, target, changes)
    assert message in str(info.value)
    assert _dump(store) == before


# ---- R1 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "changes",
    [
        {"verification": {"passed": False, "detail": "mismatch"}},
        None,
        {"verification": {"detail": "x"}},
        {"verification": {"passed": "true"}},
    ],
    ids=["passed-false", "no-verification", "no-passed", "passed-string"],
)
def test_r1_verified_needs_passed_true(changes: dict[str, Any] | None) -> None:
    _refused(_store_at("executed"), "executed", "verified", changes, "verified needs verification.passed true")


def test_r1_verified_with_passed_true_succeeds() -> None:
    store = _store_at("executed")
    result = store.transition("A1", "executed", "verified", {"verification": dict(PASSED)})
    assert (result["state"], result["verification"]) == ("verified", PASSED)
    assert [h["to_state"] for h in store.history("A1")][-1] == "verified"


# ---- R2 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "changes",
    [{"verification": dict(PASSED)}, None, {"verification": {"detail": "x"}}],
    ids=["passed-true", "no-verification", "no-passed"],
)
def test_r2_failed_after_execution_needs_passed_false(changes: dict[str, Any] | None) -> None:
    message = "executed -> failed needs verification.passed false"
    _refused(_store_at("executed"), "executed", "failed", changes, message)


def test_r2_failed_with_passed_false_then_compensated() -> None:
    store = _store_at("executed")
    assert store.transition("A1", "executed", "failed", {"verification": dict(FAILED)})["verification"] == FAILED
    assert store.transition("A1", "failed", "compensated")["state"] == "compensated"


# ---- R3 ---------------------------------------------------------------------------------------
def test_r3_executing_failed_cannot_carry_verification() -> None:
    changes = {"execution": dict(EXEC), "verification": {"passed": False}}
    _refused(_store_at("executing"), "executing", "failed", changes, "executing -> failed cannot carry verification")


@pytest.mark.parametrize("changes", [{"execution": dict(EXEC)}, None], ids=["execution-only", "nothing"])
def test_r3_executing_failed_without_verification_succeeds(changes: dict[str, Any] | None) -> None:
    result = _store_at("executing").transition("A1", "executing", "failed", changes)
    assert result["state"] == "failed"
    assert "verification" not in result


# ---- R4 ---------------------------------------------------------------------------------------
def test_r4_executing_key_must_equal_action_id() -> None:
    store = _store_at("approved")
    _refused(store, "approved", "executing", {"execution": {"idempotency_key": "OTHER"}}, KEY_MESSAGE)
    result = store.transition("A1", "approved", "executing", {"execution": {"idempotency_key": "A1"}})
    assert result["state"] == "executing"


@pytest.mark.parametrize(("state", "target"), [("executing", "executed"), ("executing", "failed"), ("failed", "compensated")])
def test_r4_a_changed_key_is_refused_after_executing(state: str, target: str) -> None:
    changes: dict[str, Any] = {"execution": {"idempotency_key": "OTHER"}}
    message = "execution.idempotency_key is already set and cannot change"
    _refused(_store_at(state), state, target, changes, message)


@pytest.mark.parametrize(("state", "target"), [("executing", "executed"), ("executing", "failed"), ("failed", "compensated")])
def test_r4_a_foreign_key_already_stored_blocks_every_execution_state(state: str, target: str) -> None:
    """A record that holds a foreign key (no API call can write one now) cannot move on."""
    store = _store_at(state)
    db = sqlite3.connect(store.path)
    try:
        with db:
            db.execute("UPDATE action_requests SET record = json_set(record, '$.execution.idempotency_key', 'OTHER')")
    finally:
        db.close()
    _refused(store, state, target, {"execution": {"idempotency_key": "OTHER"}}, KEY_MESSAGE)


# ---- R5 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "changes",
    [{"execution": {"erp_op": "create_quote", "attempts": 1}}, None],
    ids=["execution-without-key", "no-execution"],
)
def test_r5_executing_needs_the_idempotency_key(changes: dict[str, Any] | None) -> None:
    _refused(_store_at("approved"), "approved", "executing", changes, "executing needs execution.idempotency_key")


# ---- R6 ---------------------------------------------------------------------------------------
GATE_FULL = {
    "mode": "required",
    "approval_required": True,
    "matched_clauses": [{"source": "gate"}],
    "autonomy_level": 2,
    "approver_role": "sales-manager",
}


def test_r6_gate_unknown_key_is_refused_on_a_transition() -> None:
    store = ActionStore()
    store.create(_record())
    changes = {"gate": {**AUTO_GATE, "note": "x"}, "approval": dict(AUTO)}
    _refused(store, "simulated", "approved", changes, UNKNOWN)


@pytest.mark.parametrize("key", sorted(GATE_FULL))
def test_r6_every_known_gate_key_is_accepted(key: str) -> None:
    store = ActionStore()
    store.create(_record())
    gate = {**AUTO_GATE, key: GATE_FULL[key]}
    gate["approval_required"] = False
    result = store.transition("A1", "simulated", "approved", {"gate": gate, "approval": dict(AUTO)})
    assert result["gate"] == gate


def test_r6_create_accepts_the_fallback_and_the_full_gate_but_not_an_unknown_key() -> None:
    store = ActionStore()
    assert store.create(_record(action_id="F1", gate={"approval_required": True}))["gate"] == {"approval_required": True}
    assert store.create(_record(action_id="F2", gate=dict(GATE_FULL)))["gate"] == GATE_FULL
    with pytest.raises(InvalidRecord, match="Additional properties are not allowed"):
        store.create(_record(action_id="F3", gate={"approval_required": True, "note": "x"}))


@pytest.mark.parametrize(
    ("state", "target", "field", "changes"),
    [
        ("approved", "executing", "execution", {"idempotency_key": "A1", "note": "x"}),
        ("executing", "executed", "execution", {"idempotency_key": "A1", "note": "x"}),
        ("executed", "verified", "verification", {**PASSED, "note": "x"}),
        ("executed", "failed", "verification", {**FAILED, "note": "x"}),
    ],
)
def test_r6_unknown_key_in_execution_or_verification_is_refused(
    state: str, target: str, field: str, changes: dict[str, Any]
) -> None:
    _refused(_store_at(state), state, target, {field: changes}, UNKNOWN)


def test_r6_every_known_execution_and_verification_key_is_accepted() -> None:
    store = _store_at("approved")
    execution = dict(EXEC)
    assert store.transition("A1", "approved", "executing", {"execution": execution})["execution"] == execution
    execution = {**execution, "erp_refs": {"q": "Q1"}}
    assert store.transition("A1", "executing", "executed", {"execution": execution})["execution"] == execution
    assert store.transition("A1", "executed", "verified", {"verification": dict(PASSED)})["verification"] == PASSED
