"""Action request store and state machine (docs/specs/gateway.md section 7, XAIOS-58).

The expected transition table is written out here on its own, not imported from the store, so
that adding or removing a transition in the store fails these tests. Data lives in tmp_path.
"""

from __future__ import annotations

import itertools
import multiprocessing
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import clock, context
from aios.gateway.store import (
    ActionStore,
    ActionStoreError,
    DuplicateAction,
    IllegalTransition,
    InvalidRecord,
    UnknownActionRequest,
)
from jsonschema import Draft202012Validator

REPO = Path(__file__).resolve().parents[2]
SCHEMA = yaml.safe_load((REPO / "config/schemas/action-request.schema.yaml").read_text(encoding="utf-8"))
ALL_STATES = SCHEMA["properties"]["state"]["enum"]

ALLOWED = {
    ("simulated", "approved"),
    ("simulated", "pending_approval"),
    ("simulated", "expired"),
    ("pending_approval", "approved"),
    ("pending_approval", "denied"),
    ("pending_approval", "expired"),
    ("approved", "executing"),
    ("approved", "expired"),
    ("executing", "executed"),
    ("executing", "failed"),
    ("executed", "verified"),
    ("executed", "failed"),
    ("failed", "compensated"),
}
# How to reach each state through allowed transitions only.
PATHS = {
    "simulated": ["simulated"],
    "rejected": ["rejected"],
    "pending_approval": ["simulated", "pending_approval"],
    "approved": ["simulated", "approved"],
    "denied": ["simulated", "pending_approval", "denied"],
    "expired": ["simulated", "expired"],
    "executing": ["simulated", "approved", "executing"],
    "executed": ["simulated", "approved", "executing", "executed"],
    "verified": ["simulated", "approved", "executing", "executed", "verified"],
    "failed": ["simulated", "approved", "executing", "failed"],
    "compensated": ["simulated", "approved", "executing", "failed", "compensated"],
}
START = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
# Entering `approved` needs a decision (XAIOS-94) and, since XAIOS-108, a legal path: automatic
# (`auto_by_policy` on a gate that needs no approval) or human (through `pending_approval`).
AUTO_GATE = {"mode": "off", "approval_required": False}
AUTO = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": START.isoformat()}
PENDING = {"item_id": "AP-1"}
HUMAN = {"item_id": "AP-1", "decided_by": "u1", "decision": "approved", "decided_at": START.isoformat()}
REJECTED = {**HUMAN, "decision": "rejected"}
LEGAL_CHANGES = {
    ("simulated", "approved"): {"approval": AUTO},
    ("simulated", "pending_approval"): {"approval": PENDING},
    ("pending_approval", "approved"): {"approval": HUMAN},
    ("pending_approval", "denied"): {"approval": REJECTED},
}
# XAIOS-114: the idempotency key (the action_id) is set on the way into `executing`; a record that
# reaches `verified` or fails after execution carries a verification result that agrees with it.
VERIFIED = {"passed": True, "detail": "read back"}
VERIFY_FAILED = {"passed": False, "detail": "mismatch"}


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def _record(action_id: str = "A1", state: str = "simulated", **extra: Any) -> dict[str, Any]:
    record = {
        "action_id": action_id,
        "tenant_id": "t-test",
        "case_id": "C-1",
        "step_item_id": "S-1",
        "action_type": "quote.issue",
        "actor": "o2c-sales",
        "state": state,
        "payload": {"customer_id": "CU-1", "note": "報價"},
        "payload_hash": "hash-1",
        "created_at": START.isoformat(),
        "policy_version": "v1",
    }
    record.update(extra)
    return record


def _reach(store: ActionStore, state: str, action_id: str = "A1") -> None:
    path = PATHS[state]
    store.create(_record(action_id, path[0], gate=AUTO_GATE))
    for source, target in itertools.pairwise(path):
        store.transition(action_id, source, target, _legal(source, target, action_id))


def _legal(source: str, target: str, action_id: str = "A1") -> dict[str, Any] | None:
    changes = LEGAL_CHANGES.get((source, target))
    if changes is not None:
        return {"approval": dict(changes["approval"])}
    if (source, target) == ("approved", "executing"):
        return {"execution": {"idempotency_key": action_id}}
    if (source, target) == ("executed", "verified"):
        return {"verification": dict(VERIFIED)}
    if (source, target) == ("executed", "failed"):
        return {"verification": dict(VERIFY_FAILED)}
    return None


def _dump(store: ActionStore) -> tuple[list, list]:
    db = sqlite3.connect(store.path)
    try:
        return (
            db.execute("SELECT * FROM action_requests ORDER BY action_id").fetchall(),
            db.execute("SELECT * FROM state_history ORDER BY seq").fetchall(),
        )
    finally:
        db.close()


def test_every_schema_state_but_submitted_is_covered() -> None:
    assert set(PATHS) == set(ALL_STATES) - {"submitted"}
    assert "submitted" in ALL_STATES


@pytest.mark.parametrize(("source", "target"), sorted(ALLOWED))
def test_allowed_transition_updates_state_history_and_time(source: str, target: str) -> None:
    store = ActionStore()
    with clock.use_clock(clock.FixedClock(START)) as fixed:
        _reach(store, source)
        before = store.history("A1")
        fixed.advance(timedelta(minutes=5))
        result = store.transition("A1", source, target, _legal(source, target))
    later = (START + timedelta(minutes=5)).isoformat()
    assert result == store.get("A1")
    assert result["state"] == target
    assert result["updated_at"] == later
    assert result["created_at"] == START.isoformat()
    assert store.history("A1") == [*before, {"from_state": source, "to_state": target, "at": later}]


@pytest.mark.parametrize(
    ("source", "target"),
    sorted((s, t) for s in PATHS for t in ALL_STATES if (s, t) not in ALLOWED),
)
def test_every_other_transition_is_refused(source: str, target: str) -> None:
    store = ActionStore()
    _reach(store, source)
    before = _dump(store)
    with pytest.raises(IllegalTransition):
        store.transition("A1", source, target)
    assert _dump(store) == before


@pytest.mark.parametrize("target", ALL_STATES)
def test_submitted_has_no_way_out(target: str) -> None:
    store = ActionStore()
    store.create(_record())
    db = sqlite3.connect(store.path)  # a state no API call can produce
    with db:
        db.execute(
            "UPDATE action_requests SET state = 'submitted', "
            "record = replace(record, '\"state\":\"simulated\"', '\"state\":\"submitted\"')"
        )
    db.close()
    assert store.get("A1")["state"] == "submitted"
    before = _dump(store)
    with pytest.raises(IllegalTransition):
        store.transition("A1", "submitted", target)
    assert _dump(store) == before


@pytest.mark.parametrize("state", sorted(set(ALL_STATES) - {"simulated", "rejected"}))
def test_illegal_initial_state_is_refused(state: str) -> None:
    store = ActionStore()
    with pytest.raises(IllegalTransition):
        store.create(_record(state=state))
    assert _dump(store) == ([], [])


def test_stale_from_state_is_refused_even_if_target_is_legal_from_the_current_state() -> None:
    """A caller that decided to auto-approve a `simulated` request must not approve a pending one."""
    store = ActionStore()
    _reach(store, "pending_approval")
    before = _dump(store)
    with pytest.raises(IllegalTransition, match="is 'pending_approval', not 'simulated'"):
        store.transition("A1", "simulated", "approved")
    assert _dump(store) == before


def _fail_history(store: ActionStore) -> None:
    db = sqlite3.connect(store.path)
    with db:
        db.execute(
            "CREATE TRIGGER fail_history BEFORE INSERT ON state_history "
            "BEGIN SELECT RAISE(ABORT, 'history write failed'); END"
        )
    db.close()


def test_history_failure_rolls_back_the_transition() -> None:
    store = ActionStore()
    _reach(store, "approved")
    _fail_history(store)
    before = _dump(store)
    with pytest.raises(sqlite3.DatabaseError, match="history write failed"):
        store.transition("A1", "approved", "executing", _legal("approved", "executing"))
    assert _dump(store) == before


def test_history_failure_rolls_back_the_creation() -> None:
    store = ActionStore()
    _fail_history(store)
    with pytest.raises(sqlite3.DatabaseError, match="history write failed"):
        store.create(_record())
    assert _dump(store) == ([], [])


def test_two_processes_only_one_wins(data_root: Path) -> None:
    from _gateway_workers import race_to_executing

    store = ActionStore()
    ids = [f"A{i}" for i in range(15)]
    for action_id in ids:
        _reach(store, "approved", action_id)
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    workers = [
        ctx.Process(target=race_to_executing, args=(str(data_root), ids, barrier, results))
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    outcomes = [results.get(timeout=120) for _ in range(2 * len(ids))]
    for worker in workers:
        worker.join(timeout=60)
        assert worker.exitcode == 0
    for action_id in ids:
        assert sorted(o for i, o in outcomes if i == action_id) == ["refused", "won"]
        assert [h["to_state"] for h in store.history(action_id)] == ["simulated", "approved", "executing"]


def test_record_is_persisted_in_the_tenant_directory_and_matches_the_schema(data_root: Path) -> None:
    ActionStore().create(_record(run_id="run-1", derived={"amount_twd": 5}))
    reopened = ActionStore()
    assert reopened.path == data_root / "t-test" / "gateway" / "actions.sqlite"
    assert reopened.path.is_file()
    record = reopened.get("A1")
    Draft202012Validator(SCHEMA).validate(record)
    assert record == _record(run_id="run-1", derived={"amount_twd": 5}, updated_at=START.isoformat())
    assert reopened.history("A1") == [{"from_state": None, "to_state": "simulated", "at": START.isoformat()}]


def _without(name: str) -> dict[str, Any]:
    record = _record("A2")
    del record[name]
    return record


@pytest.mark.parametrize(
    "record",
    [
        *[pytest.param(_without(name), id=f"missing-{name}") for name in SCHEMA["required"]],
        pytest.param(_record("A2", surprise=1), id="undeclared-field"),
        pytest.param(_record("A2", payload="text"), id="wrong-type"),
        pytest.param(_record("A2", created_at="yesterday"), id="bad-date-time"),
        pytest.param(_record("A2", payload={"x": float("nan")}), id="not-json"),
        pytest.param(_record("A2", tenant_id="another"), id="other-tenant"),
    ],
)
def test_invalid_record_is_refused(record: dict[str, Any]) -> None:
    store = ActionStore()
    store.create(_record())
    before = _dump(store)
    with pytest.raises(InvalidRecord):
        store.create(record)
    assert _dump(store) == before


def test_duplicate_action_id_is_refused() -> None:
    store = ActionStore()
    store.create(_record())
    before = _dump(store)
    with pytest.raises(DuplicateAction):
        store.create(_record(payload={"other": 1}))
    assert _dump(store) == before


@pytest.mark.parametrize(
    "field",
    sorted(set(SCHEMA["properties"]) - {"gate", "approval", "execution", "verification"}),
)
def test_bound_fields_cannot_be_changed_by_a_transition(field: str) -> None:
    store = ActionStore()
    _reach(store, "approved")
    before = _dump(store)
    with pytest.raises(InvalidRecord, match=field):
        store.transition("A1", "approved", "executing", {field: {"changed": True}})
    assert _dump(store) == before


def test_transition_stores_mutable_fields_and_validates_them() -> None:
    store = ActionStore()
    _reach(store, "approved")
    with pytest.raises(InvalidRecord):
        store.transition("A1", "approved", "executing", {"execution": {"attempts": "one"}})
    assert store.get("A1")["state"] == "approved"
    changes = {"execution": {"idempotency_key": "A1", "attempts": 1}}
    result = store.transition("A1", "approved", "executing", changes)
    assert result["execution"] == {"idempotency_key": "A1", "attempts": 1}
    assert result["payload"] == _record()["payload"]
    assert result["payload_hash"] == "hash-1"


def test_unknown_action_id() -> None:
    store = ActionStore()
    for call in (
        lambda: store.get("nope"),
        lambda: store.history("nope"),
        lambda: store.transition("nope", "approved", "executing"),
    ):
        with pytest.raises(UnknownActionRequest):
            call()
    assert issubclass(UnknownActionRequest, ActionStoreError)
