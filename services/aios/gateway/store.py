"""Persistent store and state machine of action requests (docs/specs/gateway.md section 7).

SQLite file ``<data root>/<tenant>/gateway/actions.sqlite`` with two tables: ``action_requests``
(one validated record per action, ``config/schemas/action-request.schema.yaml``) and
``state_history`` (one row per state change). Both are written in one transaction.

Rules, all enforced here so that no caller can get around them:

- A record is created in ``simulated`` or ``rejected`` only; every later change follows
  :data:`TRANSITIONS`. ``submitted`` stays in the schema enum but has no way in or out (D34).
- :meth:`ActionStore.transition` is a compare-and-set: the caller names the state it decided on
  (``from_state``); if the record has moved on meanwhile the transition is refused, even if the
  target would be legal from the new state.
- Everything bound at creation stays as created (payload, payload_hash, actor, case, derived,
  ...). A transition may only set the fields in :data:`MUTABLE_FIELDS`.
- Each transition may write only the control fields allowed for it (:data:`GATE_FROM`,
  :data:`APPROVAL_TO`, :data:`EXECUTION_TO`, :data:`VERIFICATION_TO`); a non-null ``approval``
  field never changes or clears (same for ``execution``, except that ``attempts`` may grow, and
  ``verification``; ``gate`` is set once); ``approved`` needs a decider and a time, ``auto_by_policy``
  from ``simulated`` on a gate with ``approval_required`` false, a human ``approved`` only from
  ``pending_approval`` with its item; ``denied`` needs ``rejected`` with decider and time
  (XAIOS-108); ``create`` takes no ``approval``, ``execution`` or ``verification``.
- The merged record may not contradict itself (XAIOS-114): ``verified`` needs ``verification.passed``
  true, ``executed -> failed`` needs it false, ``executing -> failed`` carries no ``verification``;
  ``execution.idempotency_key``, when present, equals the ``action_id`` (gateway.md 4.3), and
  ``approved -> executing`` needs it; a finished verification (``verified``, ``executed ->
  failed``) needs ``verification.at`` (XAIOS-229). ``gate``, ``approval``, ``execution`` and ``verification``
  are closed objects in the schema: a key outside its list is refused.
  A refused transition changes neither the record nor the history (XAIOS-94).
- ``tenant_id`` must be the tenant of the run context; there is no tenant parameter.

This module writes no evidence; the callers of :meth:`transition` do (D34, XAIOS-60 to 62).
All refusals are internal exceptions (:class:`ActionStoreError`), not tool error codes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from aios.common import clock
from aios.common.context import REPO_ROOT, get_context
from aios.common.ids import canonical_json

__all__ = [
    "APPROVAL_TO",
    "DB_NAME",
    "EXECUTION_TO",
    "GATE_FROM",
    "INITIAL_STATES",
    "MUTABLE_FIELDS",
    "TRANSITIONS",
    "VERIFICATION_TO",
    "ActionStore",
    "ActionStoreError",
    "DuplicateAction",
    "IllegalTransition",
    "InvalidRecord",
    "UnknownActionRequest",
    "read_action_state",
]

DB_NAME = "actions.sqlite"
SCHEMA_PATH = Path("config") / "schemas" / "action-request.schema.yaml"

INITIAL_STATES = frozenset({"simulated", "rejected"})
# Every state change that exists. A state that is not a key is terminal (or, for ``submitted``,
# unreachable and without a way out).
TRANSITIONS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "simulated": frozenset({"approved", "pending_approval", "expired"}),
        "pending_approval": frozenset({"approved", "denied", "expired"}),
        "approved": frozenset({"executing", "expired"}),
        "executing": frozenset({"executed", "failed"}),
        "executed": frozenset({"verified", "failed"}),
        "failed": frozenset({"compensated"}),
    }
)
MUTABLE_FIELDS = frozenset({"gate", "approval", "execution", "verification"})
# Which transitions may write which control field (XAIOS-94). ``gate`` is also allowed at create.
GATE_FROM: Mapping[str, frozenset[str]] = MappingProxyType(
    {"simulated": frozenset({"approved", "pending_approval"})}
)
APPROVAL_TO = frozenset({"pending_approval", "approved", "denied"})
EXECUTION_TO = frozenset({"executing", "executed", "failed", "compensated"})
VERIFICATION_TO = frozenset({"verified", "failed"})

_BUSY_TIMEOUT_SECONDS = 30.0
_DDL = (
    """CREATE TABLE IF NOT EXISTS action_requests (
        action_id TEXT PRIMARY KEY, state TEXT NOT NULL, record TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS state_history (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        action_id TEXT NOT NULL REFERENCES action_requests(action_id),
        from_state TEXT, to_state TEXT NOT NULL, at TEXT NOT NULL)""",
)


def _check_frozen(name: str, old: Any, new: Any, attempts_may_grow: bool) -> None:
    """Once written, a control object keeps every non-null key; keys may only be added.

    ``attempts_may_grow`` lets an integer ``attempts`` go up (a retry), never down (XAIOS-108).
    """
    if not isinstance(old, Mapping):
        return
    if not isinstance(new, Mapping):
        raise InvalidRecord(f"{name} cannot be replaced by a non-object")
    for key, value in old.items():
        if value is None:
            continue
        if attempts_may_grow and key == "attempts" and isinstance(value, int):
            current = new.get(key)
            if not isinstance(current, int) or isinstance(current, bool) or current < value:
                raise InvalidRecord(f"{name}.attempts cannot decrease")
        elif new.get(key, None) != value:
            raise InvalidRecord(f"{name}.{key} is already set and cannot change")


def _need_decider_and_time(approval: Mapping[str, Any], key: str, state: str) -> None:
    """``decided_by`` a non-blank string, ``decided_at`` a timezone-aware ISO-8601 time (XAIOS-108)."""
    value = approval.get(key)
    if value is None:
        raise InvalidRecord(f"{state} needs approval.{key}")
    if key == "decided_by" and not (isinstance(value, str) and value.strip()):
        raise InvalidRecord("approval.decided_by must be a non-empty string")
    if key == "decided_at" and not (isinstance(value, str) and _is_date_time(value)):
        raise InvalidRecord("approval.decided_at must be an ISO-8601 timestamp")


class ActionStoreError(Exception):
    """The store refused the operation; nothing was changed."""


class InvalidRecord(ActionStoreError):
    """The record does not satisfy the schema, or a change touches a bound field."""


class DuplicateAction(ActionStoreError):
    """A record with this action_id already exists."""


class UnknownActionRequest(ActionStoreError):
    """No record with this action_id."""


class IllegalTransition(ActionStoreError):
    """The state change is not in the table, or the record is not in the expected state."""


_FORMATS = FormatChecker(formats=())


@_FORMATS.checks("date-time")
def _is_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True  # the "type" keyword reports this
    try:
        return "T" in value and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def read_action_state(action_id: str) -> str:
    """The state of one action request, read-only; creates no file, directory or table (XAIOS-123).

    For the tracker server, which must not create the gateway store: a store that does not
    exist, a request that is not in it or a file that cannot be read all raise (the caller
    treats the action as unverified, D37).
    """
    path = get_context().data_dir / "gateway" / DB_NAME
    if not path.is_file():
        raise UnknownActionRequest(f"no action request '{action_id}'")
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)
    try:
        row = db.execute("SELECT state FROM action_requests WHERE action_id = ?", (action_id,)).fetchone()
    finally:
        db.close()
    if row is None:
        raise UnknownActionRequest(f"no action request '{action_id}'")
    return str(row[0])


class ActionStore:
    """The action requests of the context's tenant. One short connection per operation."""

    def __init__(self, root: Path | None = None) -> None:
        context = get_context()
        self._tenant = context.tenant
        schema_text = ((REPO_ROOT if root is None else root) / SCHEMA_PATH).read_text(encoding="utf-8")
        self._validator = Draft202012Validator(yaml.safe_load(schema_text), format_checker=_FORMATS)
        self.path = context.data_dir / "gateway" / DB_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            for statement in _DDL:
                db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction: the write lock is taken before anything is read."""
        db = sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        finally:
            db.close()

    def _serialize(self, record: Mapping[str, Any]) -> str:
        errors = sorted(self._validator.iter_errors(record), key=lambda e: list(map(str, e.path)))
        if errors:
            detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors)
            raise InvalidRecord(f"action request does not match the schema: {detail}")
        if record["tenant_id"] != self._tenant:
            raise InvalidRecord("action request belongs to another tenant")
        try:
            return canonical_json(dict(record))
        except (TypeError, ValueError) as exc:
            raise InvalidRecord(f"action request is not JSON data: {exc}") from exc

    def create(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Store a new request in ``simulated`` or ``rejected`` and its first history row."""
        new = dict(record)
        if "updated_at" not in new and "created_at" in new:
            new["updated_at"] = new["created_at"]
        prefilled = sorted({"approval", "execution", "verification"} & set(new))
        if prefilled:
            raise InvalidRecord(f"an action request cannot be created with {', '.join(prefilled)}")
        text = self._serialize(new)
        if new["state"] not in INITIAL_STATES:
            raise IllegalTransition(f"an action request cannot start in state '{new['state']}'")
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM action_requests WHERE action_id = ?", (new["action_id"],)).fetchone():
                raise DuplicateAction(f"action request '{new['action_id']}' already exists")
            db.execute(
                "INSERT INTO action_requests (action_id, state, record) VALUES (?, ?, ?)",
                (new["action_id"], new["state"], text),
            )
            self._add_history(db, new["action_id"], None, new["state"], new["updated_at"])
        return json.loads(text)

    def transition(
        self,
        action_id: str,
        from_state: str,
        to_state: str,
        changes: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Move a request from ``from_state`` to ``to_state`` and return the new record."""
        changes = dict(changes or {})
        bound = sorted(set(changes) - MUTABLE_FIELDS)
        if bound:
            raise InvalidRecord(f"a transition cannot change {', '.join(bound)}")
        if to_state not in TRANSITIONS.get(from_state, frozenset()):
            raise IllegalTransition(f"'{from_state}' -> '{to_state}' is not a state transition")
        with self._transaction() as db:
            record = self._read(db, action_id)
            if record["state"] != from_state:
                raise IllegalTransition(
                    f"action request '{action_id}' is '{record['state']}', not '{from_state}'"
                )
            self._check_writes(record, from_state, to_state, changes)
            at = clock.now().isoformat()
            record.update(changes)
            record.update(state=to_state, updated_at=at)
            self._check_decision(record, from_state, to_state)
            text = self._serialize(record)
            db.execute(
                "UPDATE action_requests SET state = ?, record = ? WHERE action_id = ?",
                (to_state, text, action_id),
            )
            self._add_history(db, action_id, from_state, to_state, at)
        return json.loads(text)

    @staticmethod
    def _check_writes(
        record: Mapping[str, Any], from_state: str, to_state: str, changes: Mapping[str, Any]
    ) -> None:
        """Refuse control fields this transition may not write, and any rewrite of a decision."""
        allowed = {
            "gate": to_state in GATE_FROM.get(from_state, frozenset()),
            "approval": to_state in APPROVAL_TO,
            "execution": to_state in EXECUTION_TO,
            "verification": to_state in VERIFICATION_TO,
        }
        for field in sorted(changes):
            if not allowed[field]:
                raise InvalidRecord(f"'{from_state}' -> '{to_state}' cannot write {field}")
        if "gate" in changes:
            old_gate = record.get("gate")
            if old_gate is not None and changes["gate"] != old_gate:
                raise InvalidRecord("gate is already set and cannot change")
        for field, attempts_may_grow in (("approval", False), ("execution", True), ("verification", False)):
            if field in changes:
                _check_frozen(field, record.get(field), changes[field], attempts_may_grow)

    @staticmethod
    def _check_decision(record: Mapping[str, Any], from_state: str, to_state: str) -> None:
        """Refuse a decision that cannot be audited, checked on the merged record (XAIOS-108)."""
        approval = record.get("approval")
        approval = approval if isinstance(approval, Mapping) else {}
        if to_state == "pending_approval":
            if approval.get("item_id") is None:
                raise InvalidRecord("pending_approval needs approval.item_id")
            for key in ("decision", "decided_by", "decided_at"):
                if approval.get(key) is not None:
                    raise InvalidRecord(f"pending_approval cannot carry approval.{key}")
        elif to_state == "approved":
            for key in ("decided_by", "decided_at"):
                _need_decider_and_time(approval, key, "approved")
            if from_state == "simulated":
                if approval.get("decision") != "auto_by_policy":
                    raise InvalidRecord("simulated -> approved needs approval.decision 'auto_by_policy'")
                if approval.get("item_id") is not None:
                    raise InvalidRecord("simulated -> approved needs approval.item_id null")
                gate = record.get("gate")
                if not isinstance(gate, Mapping) or gate.get("approval_required") is not False:
                    raise InvalidRecord("auto_by_policy needs gate.approval_required false")
            else:
                if approval.get("decision") != "approved":
                    raise InvalidRecord("pending_approval -> approved needs approval.decision 'approved'")
                if approval.get("item_id") is None:
                    raise InvalidRecord("pending_approval -> approved needs approval.item_id")
        elif to_state == "denied":
            if approval.get("decision") != "rejected":
                raise InvalidRecord("denied needs approval.decision 'rejected'")
            for key in ("decided_by", "decided_at"):
                _need_decider_and_time(approval, key, "denied")
        ActionStore._check_execution_and_verification(record, from_state, to_state)

    @staticmethod
    def _check_execution_and_verification(record: Mapping[str, Any], from_state: str, to_state: str) -> None:
        """XAIOS-114: the idempotency key is the action_id; verification agrees with the state."""
        execution = record.get("execution")
        execution = execution if isinstance(execution, Mapping) else {}
        verification = record.get("verification")
        passed = verification.get("passed") if isinstance(verification, Mapping) else None
        if to_state == "verified" and passed is not True:
            raise InvalidRecord("verified needs verification.passed true")
        if (from_state, to_state) == ("executed", "failed") and passed is not False:
            raise InvalidRecord("executed -> failed needs verification.passed false")
        finished = to_state == "verified" or (from_state, to_state) == ("executed", "failed")
        if finished and not verification.get("at"):  # the schema checks that it is a time with a timezone
            raise InvalidRecord("a finished verification needs verification.at")
        if (from_state, to_state) == ("executing", "failed") and verification is not None:
            raise InvalidRecord("executing -> failed cannot carry verification")
        if to_state in EXECUTION_TO:
            key = execution.get("idempotency_key")
            if key is not None and key != record["action_id"]:
                raise InvalidRecord("execution.idempotency_key must equal action_id")
        if to_state == "executing" and execution.get("idempotency_key") is None:
            raise InvalidRecord("executing needs execution.idempotency_key")

    def get(self, action_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            return self._read(db, action_id)

    def history(self, action_id: str) -> list[dict[str, Any]]:
        """State changes of one request, oldest first."""
        with self._transaction() as db:
            self._read(db, action_id)
            rows = db.execute(
                "SELECT from_state, to_state, at FROM state_history WHERE action_id = ? ORDER BY seq",
                (action_id,),
            ).fetchall()
        return [{"from_state": f, "to_state": t, "at": at} for f, t, at in rows]

    def list_all(self) -> list[dict[str, Any]]:
        """Every request, in any state (autonomy downgrade counts, XAIOS-229); read-only, oldest first."""
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)
        try:
            rows = db.execute("SELECT record FROM action_requests ORDER BY rowid").fetchall()
        finally:
            db.close()
        return [json.loads(row[0]) for row in rows]

    def list_for_case(self, case_id: str, action_types: Collection[str]) -> list[dict[str, Any]]:
        """Every request of ``case_id`` whose action type is in ``action_types``, in any state.

        Read-only (separation of duties, XAIOS-61); oldest first. No filter on state or actor.
        """
        wanted = set(action_types)
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)
        try:
            rows = db.execute("SELECT record FROM action_requests ORDER BY rowid").fetchall()
        finally:
            db.close()
        records = (json.loads(row[0]) for row in rows)
        return [r for r in records if r.get("case_id") == case_id and r.get("action_type") in wanted]

    def list_for_step_item(self, step_item_id: str) -> list[dict[str, Any]]:
        """Every request bound to the tracker work item ``step_item_id``, in any state; read-only, oldest first."""
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)
        try:
            rows = db.execute("SELECT record FROM action_requests ORDER BY rowid").fetchall()
        finally:
            db.close()
        records = (json.loads(row[0]) for row in rows)
        return [r for r in records if r.get("step_item_id") == step_item_id]

    @staticmethod
    def _read(db: sqlite3.Connection, action_id: str) -> dict[str, Any]:
        row = db.execute("SELECT record FROM action_requests WHERE action_id = ?", (action_id,)).fetchone()
        if row is None:
            raise UnknownActionRequest(f"no action request '{action_id}'")
        return json.loads(row[0])

    @staticmethod
    def _add_history(
        db: sqlite3.Connection, action_id: str, from_state: str | None, to_state: str, at: str
    ) -> None:
        db.execute(
            "INSERT INTO state_history (action_id, from_state, to_state, at) VALUES (?, ?, ?, ?)",
            (action_id, from_state, to_state, at),
        )
