"""Work-tracker rules layer (docs/specs/tracker-service.md section 2): create and claim.

Product-neutral: every check lives here, the adapter only translates and stores. Roles,
processes, steps, dependencies and exception types come from the configuration passed in
(``Config.roster`` and ``Config.processes``); the tenant comes only from the run context.

``TrackerRules(adapter, roster=..., processes=...)`` offers the write tools of
``contracts/tracker.tools.yaml``: ``create_item`` and ``claim_item``. Failures are raised as
:class:`~aios.common.errors.ToolError`.

Common behaviour of the write tools:

- A refusal changes nothing in the tracker and appends one ``guard_denial`` record (``data``:
  ``tool``, ``rule``, ``code``, ``actor``, ``run_id``) to the case's chain, or to ``_platform``
  when no case can be identified. The refusal stands even if that record cannot be written.
- A change is stored first (status and accompanying fields in one adapter write), then
  recorded as ``work_item_change`` evidence (plus ``exception`` for a new exception item), and
  only then commented. If the evidence cannot be written the call fails; the change is NOT
  rolled back. The returned item is read again after the comment.
- Change records are written once per item and operation (per lease for a claim), checked and
  appended under the chain lock. A repeated ``create_item`` appends whatever is missing and
  fails if it cannot. A repeated claim by the lease holder's own run appends a missing claim
  record and is still refused with ``ALREADY_CLAIMED``. Records added by such a repeat carry
  ``data.recovered`` and name the caller that added them.
- A case that is not ``open`` (any other or unreadable status included) takes no new step and
  no claim: ``INVALID_STATUS`` (D36). Exceptions can still be opened. A repeat of either call
  still adds the missing record before it is refused. The status is read just before the
  write, but the adapter can only make a write conditional on the item being written, so a
  case that leaves ``open`` between that read and the write does not stop that one write.
- Nothing the caller sends reaches the adapter unless it is on the allow list of the item
  type; ``status``, ``role``, ``process_id`` and ``owner_role`` are decided here.
- The evidence record's ``run_id`` is the run context's; the ``run_id`` argument is kept in
  ``data`` (and in the lease).
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, NoReturn

from aios.adapters.tracker.base import TrackerAdapter
from aios.common import clock
from aios.common.errors import ToolError
from aios.common.ids import idempotency_key as content_key
from aios.evidence import chain

__all__ = ["Denied", "TrackerRules"]

PLATFORM_CASE = "_platform"
# Fields a caller may give to create_item, per item type; the key set also is the set of types
# an agent may create.
_CREATE_FIELDS: Mapping[str, tuple[str, ...]] = {
    "step": ("step_id", "title", "summary_md"),
    "exception": ("exception_type", "step_id", "title", "summary_md"),
}
_PROTECTED_TYPES = frozenset({"case", "approval"})  # never created by agents
_INITIAL_STATUS: Mapping[str, str] = {"step": "ready", "exception": "open"}
_ECHO_MAX = 200  # how much of a caller's actor / run_id is copied into a denial record
# Technical bound on re-reading after another writer got in first, not a business threshold.
_CLAIM_ATTEMPTS = 5


class Denied(ToolError):
    """A call refused by a rule; ``rule`` names the row of the rule table (or ``input``)."""

    def __init__(self, rule: str, code: str, message: str) -> None:
        super().__init__(code, message)
        self.rule = rule


def _deny(rule: str, code: str, message: str) -> NoReturn:
    raise Denied(rule, code, message)


def _is_text(value: Any) -> bool:
    """A non-blank string that can be stored (no lone surrogates)."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _text(name: str, value: Any) -> str:
    if not _is_text(value):
        _deny("input", "SCHEMA_VIOLATION", f"{name} must be a non-blank string; fix it and call again.")
    return value


def _echo(value: Any) -> str:
    """A caller value in a form that can always be recorded."""
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    return value[:_ECHO_MAX].encode("utf-8", "backslashreplace").decode("utf-8")


def _agent(actor: str) -> dict[str, str]:
    return {"type": "agent", "id": actor}


def _lease_expiry(lease: Any) -> datetime | None:
    """Expiry time of a stored lease, or None if there is no readable lease."""
    try:
        expiry = datetime.fromisoformat(lease["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return expiry if expiry.tzinfo is not None else None


class TrackerRules:
    """The rules in front of one tracker adapter."""

    def __init__(
        self,
        adapter: TrackerAdapter,
        *,
        roster: Mapping[str, Mapping[str, Any]],
        processes: Mapping[str, Mapping[str, Any]],
    ) -> None:
        self._adapter = adapter
        self._roster = roster
        self._processes = processes

    # --- create_item -------------------------------------------------------------------
    def create_item(
        self, actor: str, run_id: str, type: str, case_id: str, fields: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        """Create a step or an exception of a case; return ``{"item", "created"}``."""
        target = self._peek(case_id)
        chain_case = target["id"] if target and target["type"] == "case" else PLATFORM_CASE
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            allowed = self._check_type(type)
            values = self._check_create_fields(type, fields, allowed)
            _text("idempotency_key", idempotency_key)
            case, process = self._case_and_process(case_id)
            if type == "step":
                return self._create_step(actor, run_id, entry, case, process, values)
            return self._create_exception(actor, run_id, entry, case, process, values, idempotency_key)
        except Denied as denied:
            self._record_denial("create_item", denied, actor, run_id, chain_case)
            raise

    def _create_step(
        self,
        actor: str,
        run_id: str,
        entry: Mapping[str, Any],
        case: Mapping[str, Any],
        process: Mapping[str, Any],
        values: dict[str, str],
    ) -> dict[str, Any]:
        if entry.get("kind") != "orchestrators" or entry.get("process_id") != case["process_id"]:
            _deny("creator", "FORBIDDEN_TYPE", "only the orchestrator of the case's process creates step items.")
        step_id = values.get("step_id")
        if step_id is None:
            _deny("input", "SCHEMA_VIOLATION", "fields.step_id is required for a step.")
        definition = self._step_definition(process, step_id)
        steps = self._adapter.search(type="step", case_id=case["id"])
        existing = next((item for item in steps if item["step_id"] == step_id), None)
        try:
            self._check_case_open(case["id"])
        except Denied:
            if existing is not None:
                self._recover_create(existing, actor, run_id)
            raise
        if existing is not None:  # one work item per step of a case
            return self._replayed(existing, actor, run_id)
        self._check_dependencies(definition, steps)
        stored = {
            **values,
            "case_id": case["id"],
            "process_id": case["process_id"],
            "role": definition["role"],
            "status": _INITIAL_STATUS["step"],
        }
        # The key is derived from the step, not the caller's, so "one item per step" is atomic.
        key = content_key("tracker.step", {"case_id": case["id"], "step_id": step_id})
        return self._store_new("step", stored, key, actor, run_id)

    def _create_exception(
        self,
        actor: str,
        run_id: str,
        entry: Mapping[str, Any],
        case: Mapping[str, Any],
        process: Mapping[str, Any],
        values: dict[str, str],
        caller_key: str,
    ) -> dict[str, Any]:
        if entry.get("process_id") != case["process_id"]:
            _deny("creator", "FORBIDDEN_TYPE", "only agents of the case's process open its exception items.")
        declared = {kind["id"]: kind for kind in process["proc"]["exception_types"]}
        exception_type = values.get("exception_type")
        if exception_type not in declared:
            _deny(
                "input",
                "SCHEMA_VIOLATION",
                f"fields.exception_type must be one of: {', '.join(declared)}.",
            )
        if "step_id" in values:
            self._step_definition(process, values["step_id"])
        stored = {
            **values,
            "case_id": case["id"],
            "process_id": case["process_id"],
            "owner_role": declared[exception_type]["default_owner_role"],
            "status": _INITIAL_STATUS["exception"],
        }
        key = content_key("tracker.exception", {"case_id": case["id"], "key": caller_key})
        return self._store_new("exception", stored, key, actor, run_id)

    def _store_new(
        self, item_type: str, stored: Mapping[str, Any], key: str, actor: str, run_id: str
    ) -> dict[str, Any]:
        result = self._adapter.create(item_type, stored, key)
        if not result.created:
            return self._replayed(result.item, actor, run_id)
        return {"item": self._record_change("create_item", result.item, actor, run_id), "created": True}

    def _replayed(self, item: dict[str, Any], actor: str, run_id: str) -> dict[str, Any]:
        """The item already exists: succeed only once its creation is on the chain."""
        # The item may have moved on since; the record describes its creation.
        created = {**item, "status": _INITIAL_STATUS[item["type"]], "outcome": None}
        self._write_evidence("create_item", created, actor, run_id, recovered=True)
        return {"item": item, "created": False}

    def _recover_create(self, item: dict[str, Any], actor: str, run_id: str) -> None:
        """Add a missing creation record before a refusal; the refusal stands regardless."""
        try:
            self._replayed(item, actor, run_id)
        except ToolError as exc:
            print(f"create evidence still not written (item {item['id']}): {exc}", file=sys.stderr, flush=True)

    # --- claim_item --------------------------------------------------------------------
    def claim_item(self, actor: str, run_id: str, item_id: str, lease_minutes: int) -> dict[str, Any]:
        """Lease a step to ``actor`` and move it to in_progress; return ``{"item"}``."""
        target = self._peek(item_id)
        chain_case = (target or {}).get("case_id") or PLATFORM_CASE
        step_id = (target or {}).get("step_id")
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            _text("item_id", item_id)
            lease = {"holder": actor, "run_id": run_id, "expires_at": self._expiry(lease_minutes)}
            for _attempt in range(_CLAIM_ATTEMPTS):
                item = self._existing(item_id)
                try:
                    self._check_claim(entry, item)
                except Denied as denied:
                    if denied.code == "ALREADY_CLAIMED":
                        self._recover_claim(item, actor, run_id)
                        self._check_case_open(item["case_id"])
                    raise
                self._check_case_open(item["case_id"])
                try:
                    claimed = self._adapter.transition(item_id, "in_progress", item["version"], {"lease": lease})
                except ToolError as exc:
                    if exc.code != "CONFLICT":
                        raise
                    continue  # someone else wrote first: read again and judge the new state
                return {"item": self._record_change("claim_item", claimed, actor, run_id)}
            _deny("claim", "CONFLICT", "the item keeps changing; call get_case and decide again.")
        except Denied as denied:
            self._record_denial("claim_item", denied, actor, run_id, chain_case, step_id)
            raise

    def _recover_claim(self, item: Mapping[str, Any], actor: str, run_id: str) -> None:
        """Add the claim record the holder's own run is missing; the refusal stands regardless."""
        lease = item["lease"]
        if (lease.get("holder"), lease.get("run_id")) != (actor, run_id):
            return
        try:
            self._write_evidence("claim_item", item, actor, run_id, recovered=True)
        except ToolError as exc:
            print(f"claim evidence still not written (item {item['id']}): {exc}", file=sys.stderr, flush=True)

    @staticmethod
    def _expiry(lease_minutes: Any) -> str:
        # bool is an int subclass, so the exact type is checked.
        if type(lease_minutes) is not int or lease_minutes <= 0:
            _deny("input", "SCHEMA_VIOLATION", "lease_minutes must be a positive integer.")
        try:
            return (clock.now() + timedelta(minutes=lease_minutes)).isoformat()
        except OverflowError:
            _deny("input", "SCHEMA_VIOLATION", "lease_minutes is beyond the representable time range.")

    @staticmethod
    def _check_claim(entry: Mapping[str, Any], item: Mapping[str, Any]) -> None:
        if item["type"] != "step":
            _deny("type_restriction", "FORBIDDEN_TYPE", f"only step items can be claimed, not {item['type']} items.")
        if (
            entry.get("kind") != "agents"
            or entry.get("role") != item["role"]
            or entry.get("process_id") != item["process_id"]
        ):
            _deny("claim", "ROLE_MISMATCH", "this step belongs to another role or process; do not work on it.")
        if item["status"] == "ready":
            return
        expiry = _lease_expiry(item["lease"]) if item["status"] == "in_progress" else None
        if expiry is None:
            _deny("claim", "INVALID_STATUS", f"a step in status {item['status']} cannot be claimed.")
        if clock.now() <= expiry:
            _deny("claim", "ALREADY_CLAIMED", "another lease on this step is still valid; leave the step alone.")

    # --- checks ------------------------------------------------------------------------
    def _identify(self, actor: Any) -> Mapping[str, Any]:
        _text("actor", actor)
        if actor not in self._roster:
            _deny("identity", "NOT_IN_ROSTER", "actor is not a registered agent in the roster; use your own agent id.")
        return self._roster[actor]

    @staticmethod
    def _check_type(item_type: Any) -> tuple[str, ...]:
        _text("type", item_type)
        if item_type in _PROTECTED_TYPES:
            _deny("type_restriction", "FORBIDDEN_TYPE", f"agents cannot create {item_type} items.")
        if item_type not in _CREATE_FIELDS:
            _deny("input", "SCHEMA_VIOLATION", "type must be 'step' or 'exception'.")
        return _CREATE_FIELDS[item_type]

    @staticmethod
    def _check_create_fields(item_type: str, fields: Any, allowed: tuple[str, ...]) -> dict[str, str]:
        if not isinstance(fields, Mapping):
            _deny("input", "SCHEMA_VIOLATION", "fields must be an object.")
        unknown = sorted(_echo(key) for key in fields if key not in allowed)
        if unknown:
            _deny(
                "input",
                "SCHEMA_VIOLATION",
                f"fields of a {item_type} may only be {', '.join(allowed)}; remove: {', '.join(unknown)}.",
            )
        return {name: _text(f"fields.{name}", fields[name]) for name in allowed if name in fields}

    def _existing(self, item_id: str) -> dict[str, Any]:
        try:
            return self._adapter.get(item_id)
        except ToolError as exc:
            if exc.code != "SCHEMA_VIOLATION":
                raise
            _deny("input", "SCHEMA_VIOLATION", "there is no such work item; check the id with get_case.")

    def _case_and_process(self, case_id: Any) -> tuple[dict[str, Any], Mapping[str, Any]]:
        _text("case_id", case_id)
        case = self._existing(case_id)
        if case["type"] != "case":
            _deny("input", "SCHEMA_VIOLATION", "case_id does not name a case item.")
        process = self._processes.get(case["process_id"])
        if process is None:
            _deny("input", "SCHEMA_VIOLATION", "the case has no configured process.")
        return case, process

    def _check_case_open(self, case_id: Any) -> None:
        """Fail closed: only a case that can be read and says ``open`` takes step work."""
        case = None
        if _is_text(case_id):
            try:
                case = self._adapter.get(case_id)
            except ToolError as exc:
                if exc.code != "SCHEMA_VIOLATION":
                    raise
        if case is None or case["type"] != "case" or case["status"] != "open":
            _deny(
                "case_status",
                "INVALID_STATUS",
                "the case is not open, so no step of it can be created or claimed; stop working on it.",
            )

    @staticmethod
    def _step_definition(process: Mapping[str, Any], step_id: str) -> Mapping[str, Any]:
        definition = process["steps"].get(step_id)
        if definition is None:
            _deny("step_exists", "UNKNOWN_STEP", "step_id is not a step of the case's process.")
        return definition

    @staticmethod
    def _check_dependencies(definition: Mapping[str, Any], steps: list[dict[str, Any]]) -> None:
        unmet = []
        for needed in definition["depends_on"]:
            items = [item for item in steps if item["step_id"] == needed]
            if not items or not all(
                item["status"] == "done" or (item["status"] == "cancelled" and item["outcome"] == "skipped")
                for item in items
            ):
                unmet.append(needed)
        if unmet:
            _deny(
                "dependencies",
                "DEPENDENCIES_NOT_MET",
                f"these steps are neither done nor skipped yet: {', '.join(unmet)}.",
            )

    # --- evidence and comments ---------------------------------------------------------
    def _peek(self, item_id: Any) -> dict[str, Any] | None:
        """Best-effort read, only to know which chain a refusal belongs to."""
        if not _is_text(item_id):
            return None
        try:
            return self._adapter.get(item_id)
        except ToolError:
            return None  # the checks read again and report real store failures

    def _record_denial(
        self,
        tool: str,
        denied: Denied,
        actor: Any,
        run_id: Any,
        case_id: str,
        step_id: str | None = None,
    ) -> None:
        try:
            chain.append(
                case_id,
                "guard_denial",
                _agent(_echo(actor)),
                f"{tool} refused by rule {denied.rule}: {denied.code}",
                data={
                    "tool": tool,
                    "rule": denied.rule,
                    "code": denied.code,
                    "actor": _echo(actor),
                    "run_id": _echo(run_id),
                },
                step_id=step_id,
            )
        except Exception as exc:  # noqa: BLE001 - the refusal must reach the caller whatever happens
            print(
                f"guard_denial evidence not written ({tool}, {denied.rule}, {denied.code}): {exc}",
                file=sys.stderr,
                flush=True,
            )

    def _record_change(
        self, operation: str, item: Mapping[str, Any], actor: str, run_id: str, note: str | None = None
    ) -> dict[str, Any]:
        """After the item was written: evidence, then the comment; return the item read again."""
        self._write_evidence(operation, item, actor, run_id)
        if note is not None:
            self._adapter.comment(item["id"], note, author=actor)
        return self._adapter.get(item["id"])

    @staticmethod
    def _write_evidence(
        operation: str, item: Mapping[str, Any], actor: str, run_id: str, *, recovered: bool = False
    ) -> None:
        """Put the records of ``operation`` on the case's chain, skipping those already there."""
        data = {
            "operation": operation,
            "item_id": item["id"],
            "item_type": item["type"],
            "to_status": item["status"],
            "outcome": item.get("outcome"),
            "actor": actor,
            "run_id": run_id,
        }
        if recovered:
            data["recovered"] = True
        # What makes a record "the same one": item and operation, and for a claim the lease.
        ref = {"type": "work_item", "id": item["id"], "operation": operation}
        if operation == "claim_item" and item.get("lease"):
            ref["lease_expires_at"] = item["lease"]["expires_at"]
        records = [("work_item_change", f"{operation}: {item['type']} {item['id']} is {item['status']}", data)]
        if operation == "create_item" and item["type"] == "exception":
            records.append(
                (
                    "exception",
                    f"exception {item['exception_type']} opened for {item['owner_role']}",
                    {**data, "exception_type": item["exception_type"], "owner_role": item["owner_role"]},
                )
            )
        try:
            chain._append_missing(
                item["case_id"],
                [
                    {
                        "kind": kind,
                        "actor": _agent(actor),
                        "summary": summary,
                        "data": content,
                        "step_id": item.get("step_id"),
                        "refs": [ref],
                    }
                    for kind, summary, content in records
                ],
            )
        except ToolError:
            raise
        except Exception as exc:
            print(f"evidence not written ({operation}, item {item['id']}): {exc}", file=sys.stderr, flush=True)
            raise ToolError(
                "INTERNAL_ERROR",
                "The work item was changed but its evidence could not be written. Do not retry; "
                "open an exception work item.",
            ) from exc
