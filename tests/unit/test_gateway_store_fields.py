"""Which control fields each transition may write (XAIOS-94; docs/specs/gateway.md section 7, D34).

Every refusal must leave the record and the history exactly as they were. Data lives in tmp_path.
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

START = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
GATE = {"mode": "required", "approval_required": True, "autonomy_level": 2}
HUMAN = {"item_id": "AP-1", "decided_by": "boss", "decision": "approved", "decided_at": START.isoformat()}
EXEC = {"erp_op": "create_quote", "idempotency_key": "A1", "attempts": 1}
VERIFY = {"passed": True, "detail": "read back"}
SAMPLE = {"gate": GATE, "approval": HUMAN, "execution": EXEC, "verification": VERIFY}

Steps = list[tuple[str, dict[str, Any] | None]]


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


def _store_at(steps: Steps) -> ActionStore:
    store = ActionStore()
    store.create(_record())
    state = "simulated"
    for target, changes in steps:
        store.transition("A1", state, target, changes)
        state = target
    return store


PENDING: Steps = [("pending_approval", {"approval": {"item_id": "AP-1"}})]
APPROVED: Steps = [("approved", {"approval": dict(HUMAN)})]
EXECUTING: Steps = [*APPROVED, ("executing", {"execution": EXEC})]
EXECUTED: Steps = [*EXECUTING, ("executed", None)]


def _refused(store: ActionStore, state: str, target: str, changes: dict[str, Any] | None) -> None:
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.transition("A1", state, target, changes)
    assert _dump(store) == before


@pytest.mark.parametrize("field", ["approval", "execution", "verification"])
def test_create_refuses_prefilled_control_fields(field: str) -> None:
    store = ActionStore()
    with pytest.raises(InvalidRecord, match=field):
        store.create(_record(**{field: dict(SAMPLE[field])}))
    assert _dump(store) == ([], [])


def test_create_still_accepts_gate() -> None:
    assert ActionStore().create(_record(gate=GATE))["gate"] == GATE


@pytest.mark.parametrize(
    "rewrite",
    [
        {"approval": {}},
        {"approval": {**HUMAN, "decided_by": "someone-else"}},
        {"approval": {**HUMAN, "decision": None}},
    ],
    ids=["replace-with-empty", "change-decided-by", "null-decision"],
)
def test_approval_cannot_be_rewritten_when_executing(rewrite: dict[str, Any]) -> None:
    store = _store_at(APPROVED)
    _refused(store, "approved", "executing", rewrite)


def test_pending_approval_can_be_completed_with_the_decision() -> None:
    store = _store_at(PENDING)
    result = store.transition("A1", "pending_approval", "approved", {"approval": dict(HUMAN)})
    assert result["state"] == "approved"
    assert result["approval"] == HUMAN


def test_decision_cannot_swap_the_approval_item() -> None:
    store = _store_at(PENDING)
    _refused(store, "pending_approval", "approved", {"approval": {**HUMAN, "item_id": "AP-2"}})


def test_decision_cannot_clear_the_approval_item() -> None:
    store = _store_at(PENDING)
    changes = {"approval": {k: v for k, v in HUMAN.items() if k != "item_id"}}
    _refused(store, "pending_approval", "approved", changes)


@pytest.mark.parametrize(
    ("steps", "source", "approval"),
    [
        ([], "simulated", None),
        (PENDING, "pending_approval", None),
        (PENDING, "pending_approval", {"item_id": "AP-1", "decision": "rejected"}),
        ([], "simulated", {"decision": "rejected"}),
    ],
    ids=["simulated-missing", "pending-missing", "pending-rejected", "simulated-rejected"],
)
def test_approved_needs_a_valid_decision(steps: Steps, source: str, approval: dict[str, Any] | None) -> None:
    store = _store_at(steps)
    _refused(store, source, "approved", None if approval is None else {"approval": approval})


def test_auto_by_policy_is_a_valid_decision() -> None:
    result = _store_at([]).transition("A1", "simulated", "approved", {"approval": {"decision": "auto_by_policy"}})
    assert result["state"] == "approved"


def test_gate_cannot_change_after_approval() -> None:
    store = _store_at(APPROVED)
    _refused(store, "approved", "executing", {"gate": {**GATE, "mode": "off"}})


@pytest.mark.parametrize("target", ["approved", "pending_approval"])
def test_gate_may_be_written_when_leaving_simulated(target: str) -> None:
    approval = dict(HUMAN) if target == "approved" else {"item_id": "AP-1"}
    result = _store_at([]).transition("A1", "simulated", target, {"gate": GATE, "approval": approval})
    assert result["gate"] == GATE


def test_gate_not_allowed_when_simulated_expires() -> None:
    _refused(_store_at([]), "simulated", "expired", {"gate": GATE})


@pytest.mark.parametrize(
    ("steps", "source", "target", "field", "extra"),
    [
        ([], "simulated", "pending_approval", "execution", {"approval": {"item_id": "AP-1"}}),
        ([], "simulated", "approved", "verification", {"approval": dict(HUMAN)}),
        (APPROVED, "approved", "executing", "approval", {}),
        (EXECUTING, "executing", "executed", "verification", {}),
        (APPROVED, "approved", "expired", "approval", {}),
        (EXECUTING, "executing", "executed", "approval", {}),
        (EXECUTING, "executing", "executed", "gate", {}),
        (EXECUTED, "executed", "verified", "execution", {}),
        (EXECUTED, "executed", "verified", "gate", {}),
        (PENDING, "pending_approval", "denied", "execution", {}),
        (PENDING, "pending_approval", "expired", "approval", {}),
        (APPROVED, "approved", "executing", "verification", {"execution": EXEC}),
    ],
)
def test_transition_writes_only_allowed_fields(
    steps: Steps, source: str, target: str, field: str, extra: dict[str, Any]
) -> None:
    store = _store_at(steps)
    _refused(store, source, target, {**extra, field: dict(SAMPLE[field])})


def test_legal_path_with_human_approval_succeeds() -> None:
    store = ActionStore()
    store.create(_record(gate=GATE))
    store.transition("A1", "simulated", "pending_approval", {"gate": GATE, "approval": {"item_id": "AP-1"}})
    store.transition("A1", "pending_approval", "approved", {"approval": dict(HUMAN)})
    store.transition("A1", "approved", "executing", {"execution": {"erp_op": "create_quote"}})
    store.transition("A1", "executing", "executed", {"execution": EXEC})
    result = store.transition("A1", "executed", "verified", {"verification": VERIFY})
    assert (result["state"], result["approval"], result["execution"]) == ("verified", HUMAN, EXEC)
    assert [h["to_state"] for h in store.history("A1")] == [
        "simulated",
        "pending_approval",
        "approved",
        "executing",
        "executed",
        "verified",
    ]


@pytest.mark.parametrize(
    ("steps", "source", "target", "field"),
    [
        (EXECUTING, "executing", "failed", "execution"),
        (EXECUTED, "executed", "failed", "verification"),
        (EXECUTED, "executed", "failed", "execution"),
    ],
)
def test_failure_path_fields_are_allowed(steps: Steps, source: str, target: str, field: str) -> None:
    store = _store_at(steps)
    assert store.transition("A1", source, target, {field: dict(SAMPLE[field])})["state"] == target


def test_compensation_may_write_execution() -> None:
    store = _store_at([*EXECUTING, ("failed", None)])
    assert store.transition("A1", "failed", "compensated", {"execution": EXEC})["state"] == "compensated"
