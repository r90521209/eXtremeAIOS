"""Work-tracker rules layer (docs/specs/tracker-service.md sections 2-4): create, claim, transition, facts, comments, case status, reads.

Product-neutral: every check lives here, the adapter only translates and stores. Roles,
processes, steps, dependencies, events, skip conditions and exception types come from the
configuration passed in (``Config.roster``, ``Config.processes`` and, for thresholds, the
tenant's ``business_rules``); the step transition table is read from the tracker contract and
the facts schemas from the paths the processes name. The tenant comes only from the run context.

``TrackerRules(adapter, roster=..., processes=..., business_rules=..., action_state=...)``
offers the write tools of ``contracts/tracker.tools.yaml``: ``create_item``, ``claim_item``,
``transition_item``, ``patch_case_facts``, ``add_comment`` and ``set_case_status``.
``action_state(action_id)`` is the gateway store's answer for one action; without it, or when it
fails, an action counts as unverified. Failures are raised as
:class:`~aios.common.errors.ToolError`.

A lease exists only while a step is ``in_progress`` (D35): every transition clears it, and a
resumed step is claimed again. ``wake_on`` and ``wake_at`` exist only while it is ``waiting``.
The reads of other items (case facts, exceptions) are not atomic with the write; only the
version of the item being written is guaranteed.

``create_approval``, ``link_action`` and ``await_approval`` are NOT tools: they are internal
functions the gateway calls in the same process (tracker-service.md section 2). They take no
actor and make no lease check, so they must never be registered with an MCP server; agents
keep getting ``FORBIDDEN_TYPE`` for approvals. They refuse with ``SCHEMA_VIOLATION``,
``INVALID_STATUS`` or ``CONFLICT`` and write no ``guard_denial`` (the gateway records its own
refusals); their evidence names the ``gateway`` service actor.

``time_out_wait`` is not a tool either: it takes only the dispatcher's service identity (D85), and its
refusals are recorded like those of the write tools.

The read tools ``get_case``, ``get_item`` and ``search_items`` (section 4, D41) write no work
item and take no actor. Text from outside the company is returned as ``{"untrusted": <value>}``
and nowhere else: ``case.facts.inquiry.raw_text`` always, and a comment body unless its author is
a roster agent or a person ``resolve_human()`` knows (default deny: anyone else is external).
Only the returned value changes; stored values never do, and text is never cut or rewritten.
An approval that a decider without the ``approver_role`` (or an agent service account) moved out
of ``pending`` is returned as ``pending`` with an ``invalid_decision`` note, and one
``guard_denial`` record per approval version is put on the case's chain (the run is the run
context's ``AIOS_RUN_ID``). :func:`invalid_decision_reason` is the one test of a decision; the
approve tool, ``expire_approval`` and the dispatcher use it too. Unknown ids fail with
``SCHEMA_VIOLATION`` and no refusal record.

Common behaviour of the write tools:

- A refusal changes nothing in the tracker and appends one ``guard_denial`` record (``data``:
  ``tool``, ``rule``, ``code``, ``actor``, ``run_id``) to the case's chain, or to ``_platform``
  when no case can be identified. The refusal stands even if that record cannot be written.
- A change is stored first (status and accompanying fields in one adapter write), then
  recorded as ``work_item_change`` evidence (plus ``exception`` for a new exception item), and
  only then commented. If the evidence cannot be written the call fails; the change is NOT
  rolled back. The returned item is read again after the comment.
- Change records are written once per item and operation (per lease for a claim, per written
  version for a transition), checked and appended under the chain lock. A repeated ``create_item`` appends whatever is missing and
  fails if it cannot. A repeated claim by the lease holder's own run appends a missing claim
  record and is still refused with ``ALREADY_CLAIMED``. Records added by such a repeat carry
  ``data.recovered`` and name the caller that added them.
- A case that is not ``open`` (any other or unreadable status included) takes no new step and
  no claim: ``INVALID_STATUS`` (D36). Exceptions can still be opened. A repeat of either call
  still adds the missing record before it is refused. The status is read just before the
  write. The local adapter then checks it again inside the write's own transaction
  (``require_open_case``), so no write gets through after the case leaves ``open``; the
  refusal is the same as for the early check. An adapter that cannot do that is protected by
  the early check only, and a case that leaves ``open`` between that read and the write does
  not stop that one write.
- An agent cannot move a case that is ``on_hold``: ``set_case_status`` refuses it with ``FORBIDDEN_TYPE``
  (rule ``held_case``, XAIOS-371). A person resumes or cancels it with ``aios.tools.case``.
- An agent cancels an ``open`` case only when a ``done`` step had an outcome the process definition says cancels
  the case; any other cancellation is ``FORBIDDEN_TYPE`` (rule ``cancel_case``, XAIOS-372).
- Nothing the caller sends reaches the adapter unless it is on the allow list of the item
  type; ``status``, ``role``, ``process_id`` and ``owner_role`` are decided here.
- The evidence record's ``run_id`` is the run context's; the ``run_id`` argument is kept in
  ``data`` (and in the lease).
"""

from __future__ import annotations

import copy
import sys
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn, TypeVar

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from aios.adapters.tracker.base import CaseNotOpen, TrackerAdapter
from aios.common import clock, conditions
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.common.ids import idempotency_key as content_key
from aios.evidence import chain, completeness, spool

__all__ = [
    "SERVICE_IDENTITIES",
    "SERVICE_PREFIX",
    "Denied",
    "TrackerRules",
    "gateway_accepted",
    "invalid_decision_reason",
    "record_invalid_decision",
]

_T = TypeVar("_T")

PLATFORM_CASE = "_platform"
# Fields a caller may give to create_item, per item type; the key set also is the set of types
# an agent may create.
_CREATE_FIELDS: Mapping[str, tuple[str, ...]] = {
    "step": ("step_id", "title", "summary_md"),
    "exception": ("exception_type", "step_id", "title", "summary_md"),
}
_PROTECTED_TYPES = frozenset({"case", "approval"})  # never created by agents
_INITIAL_STATUS: Mapping[str, str] = {"step": "ready", "exception": "open"}
# The only moves a role agent makes without holding the step's lease (D35).
_RESUMES = frozenset({("waiting", "in_progress"), ("awaiting_approval", "in_progress")})
# Gateway action states that do not count against completing a step (D37).
_IGNORED_ACTION_STATES = frozenset({"rejected", "denied", "expired"})
# ERP reads that take the owning case id; the tracker adds it itself on a skip check (D51, XAIOS-215), never from facts.
_CASE_SCOPED_ERP_READS = frozenset({"get_entities"})
_ECHO_MAX = 200  # how much of a caller's actor / run_id is copied into a denial record
# Technical bound on re-reading after another writer got in first, not a business threshold.
_CLAIM_ATTEMPTS = 5
_CASE_NOT_OPEN = "the case is not open, so no step of it can be created or claimed; stop working on it."
# Who the evidence of the gateway-only internals names (they have no agent actor).
_GATEWAY_ID = "gateway"
_GATEWAY_ACTOR = {"type": "service", "id": _GATEWAY_ID}
# Fields that must match when create_approval is repeated for the same action.
_APPROVAL_IDENTITY = ("case_id", "approver_role", "payload_hash")
# Technical bounds of the reads, not business thresholds: search_items returns at most
# _SEARCH_MAX items (_SEARCH_DEFAULT when no limit is given); get_case lists the newest
# _RECENT_COMMENTS human comments of the case.
_SEARCH_DEFAULT = 50
_SEARCH_MAX = 200
_RECENT_COMMENTS = 20
# The fields of a step / exception / approval that get_case returns (tracker-service.md section 4).
_STEP_VIEW = ("id", "step_id", "status", "role", "version", "wake_on", "wake_at", "lease", "action_ids", "outcome")
_EXCEPTION_VIEW = ("id", "exception_type", "owner_role", "step_id", "status")
_APPROVAL_VIEW = ("id", "action_id", "status", "approver_role")
_TRACKER_ACTOR = {"type": "service", "id": "tracker"}
# Service identities (D50): in-process callers that are not roster agents. The only one is the dispatcher, and
# it may do exactly two things: open an exception item (create_item, type exception), and block a step whose wait
# for an outside answer is over its time limit (time_out_wait, D85). The tracker MCP server refuses every actor
# that starts with SERVICE_PREFIX, so no agent can use this identity.
SERVICE_PREFIX = "service:"
SERVICE_IDENTITIES = ("service:dispatcher",)
_WAIT_TIMEOUT = "wait_timeout"  # the exception type of an outside answer that never came; declared by the processes


class Denied(ToolError):
    """A call refused by a rule; ``rule`` names the row of the rule table (or ``input``)."""

    def __init__(self, rule: str, code: str, message: str) -> None:
        super().__init__(code, message)
        self.rule = rule


def _deny(rule: str, code: str, message: str) -> NoReturn:
    raise Denied(rule, code, message)


_MISSING = object()


def _fact_at(facts: Any, path: str) -> Any:
    node = facts
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _check_fixed_facts(before: Any, after: Any, case_cfg: Mapping[str, Any]) -> None:
    """D54: facts a process fixes at case creation cannot be changed, added or deleted by a patch."""
    declared = case_cfg.get("case_facts_fixed_at_creation")
    if declared is None:
        return
    if not isinstance(declared, list) or not all(isinstance(path, str) and path for path in declared):
        _deny("facts_schema", "SCHEMA_VIOLATION", "the process declares malformed fixed case facts.")
    for path in declared:
        old, new = _fact_at(before, path), _fact_at(after, path)
        if (old is _MISSING) != (new is _MISSING) or (old is not _MISSING and old != new):
            _deny("fixed_facts", "FORBIDDEN_TYPE", f"case fact '{path}' is fixed when the case is opened and cannot be changed.")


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


def _is_storable(value: Any) -> bool:
    """A string (blank allowed) that can be stored."""
    return isinstance(value, str) and _is_text(value + "x")


def _echo(value: Any) -> str:
    """A caller value in a form that can always be recorded."""
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    return value[:_ECHO_MAX].encode("utf-8", "backslashreplace").decode("utf-8")


def _check_wake_fields(to_status: str, wake_on: Any, wake_at: Any) -> None:
    if to_status != "waiting":
        if wake_on is not None or wake_at is not None:
            _deny("input", "SCHEMA_VIOLATION", "wake_on and wake_at are only allowed when moving to waiting.")
        return
    if wake_on is not None and not (isinstance(wake_on, list) and all(_is_text(event) for event in wake_on)):
        _deny("input", "SCHEMA_VIOLATION", "wake_on must be a list of event ids.")
    if wake_at is None:
        return
    try:
        aware = "T" in wake_at and datetime.fromisoformat(wake_at).tzinfo is not None
    except (TypeError, ValueError):
        aware = False
    if not aware:
        _deny("input", "SCHEMA_VIOLATION", "wake_at must be an ISO 8601 time with a timezone.")


def _agent(actor: str) -> dict[str, str]:
    if actor in SERVICE_IDENTITIES:  # D50: evidence names a service as a service, not as an agent
        return {"type": "service", "id": actor.split(":", 1)[1]}
    return {"type": "agent", "id": actor}


def _lease_expiry(lease: Any) -> datetime | None:
    """Expiry time of a stored lease, or None if there is no readable lease."""
    try:
        expiry = datetime.fromisoformat(lease["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return expiry if expiry.tzinfo is not None else None


def _allows_null(schema: Any) -> bool:
    """Whether a (sub)schema accepts ``null`` as a value."""
    if not isinstance(schema, Mapping):
        return False
    kind = schema.get("type")
    if kind == "null" or (isinstance(kind, list) and "null" in kind):
        return True
    if "enum" in schema and None in schema["enum"]:
        return True
    return any(_allows_null(option) for key in ("anyOf", "oneOf") for option in schema.get(key) or [])


def _merge_patch(current: Any, patch: Mapping[str, Any], schema: Any) -> dict[str, Any]:
    """JSON merge patch (RFC 7386), except that ``null`` is stored where the schema allows it (D35)."""
    merged = dict(current) if isinstance(current, Mapping) else {}
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    for name, value in patch.items():
        sub = properties.get(name) if isinstance(properties, Mapping) else None
        if value is None:
            if _allows_null(sub):
                merged[name] = None
            else:
                merged.pop(name, None)
        elif isinstance(value, Mapping):
            merged[name] = _merge_patch(merged.get(name), value, sub)
        else:
            merged[name] = value  # arrays and scalars replace the old value as a whole
    return merged


class _ErpDisagrees(Exception):
    """A skip_when fact is not confirmed by the ERP (D51)."""


def _dig(root: Any, parts: list[str]) -> Any:
    """The value at a dotted path through mappings; ``None`` when any step is missing."""
    for part in parts:
        if not isinstance(root, Mapping) or part not in root:
            return None
        root = root[part]
    return root


def _same(erp_value: Any, fact: Any) -> bool:
    """Equal values; numbers compare exactly (``123000`` equals ``123000.0``), booleans only equal booleans."""
    if erp_value is None or fact is None:
        return False
    if isinstance(erp_value, bool) or isinstance(fact, bool):
        return isinstance(erp_value, bool) and isinstance(fact, bool) and erp_value == fact
    if isinstance(erp_value, int | float) and isinstance(fact, int | float):
        return Decimal(str(erp_value)) == Decimal(str(fact))
    return bool(erp_value == fact)


def invalid_decision_reason(
    approval: Mapping[str, Any], roster: Collection[str], resolve_human: Callable[[str], Collection[str]]
) -> str | None:
    """Why the stored decision of ``approval`` does not count; ``None`` if it does or there is no decision.

    The only definition of a valid decision: every reader and every writer over a stored decision uses it. A
    failed role lookup raises: it never makes a decision invalid.
    """
    if approval["status"] not in ("approved", "rejected"):
        return None
    decider = approval["decided_by"]
    role = approval["approver_role"]
    if not _is_text(decider):
        return "decider_unknown"
    if decider in roster:
        return "agent_service_account"
    if not _is_text(role) or role not in resolve_human(decider):
        return "missing_approver_role"
    return None


def record_invalid_decision(approval: Mapping[str, Any], tool: str, reason: str) -> None:
    """Make sure the chain has the ``guard_denial`` of this version of the invalid decision; raise if it cannot."""
    record = {
        "kind": "guard_denial",
        "actor": dict(_TRACKER_ACTOR),
        "summary": f"{tool}: decision on approval {approval['id']} refused: invalid_decision",
        "data": {
            "tool": tool,
            "rule": "invalid_decision",
            "code": "INVALID_DECISION",
            "reason": reason,
            "approval_id": approval["id"],
            "stored_status": approval["status"],
            "decided_by": _echo(approval["decided_by"]),
        },
        "step_id": None,
        "refs": [
            {"type": "work_item", "id": approval["id"], "operation": "invalid_decision", "version": approval["version"]}
        ],
    }
    chain._append_missing(approval["case_id"], [record])


def gateway_accepted(approval: Mapping[str, Any]) -> bool:
    """Has the gateway approved or denied an action on this approval item? Raise if the chain cannot tell.

    The gateway's ``approval`` record is the proof. A decision it has accepted is never replaced or expired,
    even when its decider no longer holds the role.
    """
    case_id = approval["case_id"]
    checked = chain.verify(case_id)
    if not checked.ok:
        raise chain.ChainBroken(f"the evidence chain of case {case_id} does not verify ({checked.reason})")
    return any(
        record["actor"] == _GATEWAY_ACTOR and chain.full_data(record).get("item_id") == approval["id"]
        for record in chain.read(case_id, kinds=["approval"])
    )


class TrackerRules:
    """The rules in front of one tracker adapter."""

    def __init__(
        self,
        adapter: TrackerAdapter,
        *,
        roster: Mapping[str, Mapping[str, Any]],
        processes: Mapping[str, Mapping[str, Any]],
        business_rules: Mapping[str, Any] | None = None,
        action_state: Callable[[str], str] | None = None,
        erp_read: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
        evidence_sources: tuple[Any, Any] | None = None,
        root: Path | None = None,
        case_transitions: Mapping[str, list[str]] | None = None,
    ) -> None:
        self._adapter = adapter
        self._erp_read = erp_read  # D51: read-only, in-process; without it no step may be skipped (fail closed)
        # D64: (completeness StepSource, ActionSource); without them no case may be closed (fail closed)
        self._evidence_sources = evidence_sources
        self._roster = roster
        self._processes = processes
        self._business_rules = business_rules
        self._action_state = action_state
        base = REPO_ROOT if root is None else root

        def read(path: str) -> Any:
            return yaml.safe_load((base / path).read_text(encoding="utf-8"))

        contract = read("contracts/tracker.tools.yaml")["model"]["transitions"]
        self._transitions = contract["step"]
        self._case_transitions = contract["case"] if case_transitions is None else case_transitions
        self._facts_schemas = {pid: read(p["proc"]["case"]["facts_schema"]) for pid, p in processes.items()}

    # --- create_item -------------------------------------------------------------------
    def create_item(
        self, actor: str, run_id: str, type: str, case_id: str, fields: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        """Create a step or an exception of a case; return ``{"item", "created"}``."""
        target = self._peek(case_id)
        chain_case = target["id"] if target and target["type"] == "case" else PLATFORM_CASE
        try:
            service = isinstance(actor, str) and actor in SERVICE_IDENTITIES and type == "exception"
            entry = {"kind": "service"} if service else self._identify(actor)
            _text("run_id", run_id)
            allowed = self._check_type(type)
            values = self._check_create_fields(type, fields, allowed)
            _text("idempotency_key", idempotency_key)
            case, process = self._case_and_process(case_id)
            if service:  # a service identity opens exceptions on any process
                entry = {**entry, "process_id": case["process_id"]}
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
        try:
            return self._store_new("step", stored, key, actor, run_id, require_open_case=True)
        except CaseNotOpen:  # the case left "open" after the early check: same refusal
            current = self._adapter.search(type="step", case_id=case["id"])
            existing = next((item for item in current if item["step_id"] == step_id), None)
            if existing is not None:
                self._recover_create(existing, actor, run_id)
            _deny("case_status", "INVALID_STATUS", _CASE_NOT_OPEN)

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
        self,
        item_type: str,
        stored: Mapping[str, Any],
        key: str,
        actor: str,
        run_id: str,
        *,
        require_open_case: bool = False,
    ) -> dict[str, Any]:
        if require_open_case:
            result = self._adapter.create(item_type, stored, key, require_open_case=True)
        else:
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
                # The version this write produces tells two leases with equal expiry apart.
                fields = {"lease": {**lease, "claimed_version": item["version"] + 1}}
                try:
                    claimed = self._adapter.transition(
                        item_id, "in_progress", item["version"], fields, require_open_case=True
                    )
                except CaseNotOpen:  # left "open" after the early check: not a CONFLICT, no retry
                    _deny("case_status", "INVALID_STATUS", _CASE_NOT_OPEN)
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
        if item["status"] == "ready" or (item["status"] == "in_progress" and item["lease"] is None):
            return
        expiry = _lease_expiry(item["lease"]) if item["status"] == "in_progress" else None
        if expiry is None:
            _deny("claim", "INVALID_STATUS", f"a step in status {item['status']} cannot be claimed.")
        if clock.now() <= expiry:
            _deny("claim", "ALREADY_CLAIMED", "another lease on this step is still valid; leave the step alone.")

    # --- gateway-only internals (not tools) --------------------------------------------
    def create_approval(
        self,
        action_id: str,
        case_id: str,
        step_item_id: str,
        approver_role: str,
        payload_hash: str,
        title: str,
        summary_md: str,
        run_id: str,
    ) -> dict[str, Any]:
        """Create the ``pending`` approval of an action; return ``{"item", "created"}``.

        Idempotent on ``action_id``: a repeat returns the same approval, adds only a missing
        evidence record, and is refused with ``CONFLICT`` if it names another case, approver
        role or payload hash than the stored approval.
        """
        _text("action_id", action_id)
        _text("case_id", case_id)
        _text("approver_role", approver_role)
        _text("payload_hash", payload_hash)
        _text("title", title)
        _text("run_id", run_id)
        if not _is_storable(summary_md):
            _deny("input", "SCHEMA_VIOLATION", "summary_md must be a string.")
        step = self._step_of(step_item_id)
        if step["case_id"] != case_id:
            _deny("input", "SCHEMA_VIOLATION", "step_item_id is not a step of case_id.")
        stored = {
            "case_id": case_id,
            "process_id": step["process_id"],
            "title": title,
            "summary_md": summary_md,
            "action_id": action_id,
            "approver_role": approver_role,
            "payload_hash": payload_hash,
        }
        result = self._adapter.create("approval", stored, content_key("tracker.approval", {"action_id": action_id}))
        approval = result.item
        if not result.created and any(approval[name] != stored[name] for name in _APPROVAL_IDENTITY):
            _deny("idempotency", "CONFLICT", "an approval for this action_id exists with other case, role or hash.")
        self._write_evidence(
            "create_approval",
            {**approval, "step_id": step["step_id"]},
            _GATEWAY_ID,
            run_id,
            recovered=not result.created,
            data_extra={"action_id": action_id, "step_item_id": step_item_id},
            identity=_GATEWAY_ACTOR,
        )
        return {"item": approval, "created": result.created}

    def expire_approval(self, action_id: str, run_id: str) -> dict[str, Any]:
        """Gateway-only (``cancel_action``): move the ``pending`` approval of an action to ``expired``.

        Not a tool. It can only set ``expired``, never ``approved`` or ``rejected``. An approval that
        is already expired, that has a valid human decision, or whose decision the gateway has already
        accepted (:func:`gateway_accepted`), is left as it is. Another one with an invalid decision
        counts as pending, once that decision is on the case's chain. If the roles or the chain cannot
        be read, or the record cannot be written, the call fails and the approval is not changed; if
        every attempt meets another write, the ``CONFLICT`` is raised. Returns ``{"item"}``
        (``None`` when the action has no approval). The step's status is not changed.
        """
        _text("action_id", action_id)
        _text("run_id", run_id)
        known = [a for a in self._adapter.search(type="approval") if a["action_id"] == action_id]
        if not known:
            return {"item": None}
        approval = known[0]
        for attempt in range(_CLAIM_ATTEMPTS):
            try:
                reason = self.invalid_decision_reason(approval)
                accepted = reason is not None and gateway_accepted(approval)
            except Exception as exc:
                raise ToolError(
                    "INTERNAL_ERROR",
                    "The decision on the approval could not be checked, so the approval was not changed. Do not "
                    "retry; open an exception work item.",
                ) from exc
            if accepted or (approval["status"] != "pending" and reason is None):
                break
            if reason is not None:
                try:
                    record_invalid_decision(approval, "expire_approval", reason)
                except Exception as exc:
                    raise ToolError(
                        "INTERNAL_ERROR",
                        "The invalid decision on the approval could not be recorded, so the approval was not "
                        "changed. Do not retry; open an exception work item.",
                    ) from exc
            try:
                approval = self._adapter.transition(approval["id"], "expired", approval["version"])
                break
            except ToolError as exc:
                if exc.code != "CONFLICT" or attempt == _CLAIM_ATTEMPTS - 1:
                    raise
                approval = self._adapter.get(approval["id"])  # a valid decision that got in first is left
        if approval["status"] == "expired":
            steps = self._adapter.search(type="step", case_id=approval["case_id"])
            step = next((s for s in steps if action_id in (s.get("action_ids") or [])), None)
            self._write_evidence(
                "expire_approval",
                {**approval, "step_id": step["step_id"] if step else None},
                _GATEWAY_ID,
                run_id,
                recovered=False,
                data_extra={"action_id": action_id},
                identity=_GATEWAY_ACTOR,
            )
        return {"item": approval}

    def open_gateway_exception(
        self,
        case_id: str,
        exception_type: str,
        title: str,
        summary_md: str,
        key: str,
        run_id: str,
        *,
        evidence_case: str | None = None,
    ) -> dict[str, Any]:
        """Gateway-only (D56 (4), D65): open an exception item; return ``{"item", "created"}``.

        Not a tool. It can only create an ``exception`` of a type the process declares, owned by that
        type's default role; the gateway is not one of :data:`SERVICE_IDENTITIES`. Idempotent on
        ``key``: a repeat returns the same item and adds only a missing evidence record.
        The records go to the case's chain, or to ``evidence_case`` when given (a broken chain is
        not written to).
        """
        for name, value in (("key", key), ("title", title), ("run_id", run_id)):
            _text(name, value)
        if not _is_storable(summary_md):
            _deny("input", "SCHEMA_VIOLATION", "summary_md must be a string.")
        case, process = self._case_and_process(case_id)
        declared = {kind["id"]: kind for kind in process["proc"]["exception_types"]}
        if exception_type not in declared:
            _deny("input", "SCHEMA_VIOLATION", f"exception_type must be one of: {', '.join(declared)}.")
        stored = {
            "case_id": case["id"],
            "process_id": case["process_id"],
            "exception_type": exception_type,
            "owner_role": declared[exception_type]["default_owner_role"],
            "title": title,
            "summary_md": summary_md,
            "status": _INITIAL_STATUS["exception"],
        }
        result = self._adapter.create(
            "exception", stored, content_key("tracker.exception", {"case_id": case["id"], "key": key})
        )
        # As in _replayed: the record describes the creation, whatever happened to the item since.
        self._write_evidence(
            "create_item",
            {**result.item, "status": _INITIAL_STATUS["exception"], "outcome": None},
            _GATEWAY_ID,
            run_id,
            recovered=not result.created,
            data_extra=None if evidence_case is None else {"case_id": case["id"]},
            identity=_GATEWAY_ACTOR,
            chain_case=evidence_case,
        )
        return {"item": result.item, "created": result.created}

    def decider_holds_role(self, decider: Any, role: Any) -> bool:
        """Gateway-only: is ``decider`` a human (not an agent service account) who holds ``role``?"""
        if not _is_text(decider) or not _is_text(role) or decider in self._roster:
            return False
        return role in self._adapter.resolve_human(decider)

    def link_action(self, step_item_id: str, action_id: str, run_id: str) -> dict[str, Any]:
        """Append ``action_id`` to the step's ``action_ids`` (once); return ``{"item"}``."""
        _text("action_id", action_id)
        _text("run_id", run_id)
        for _attempt in range(_CLAIM_ATTEMPTS):
            step = self._step_of(step_item_id)
            action_ids = [] if step["action_ids"] is None else step["action_ids"]
            if not isinstance(action_ids, list):
                _deny("input", "SCHEMA_VIOLATION", "the step's action_ids cannot be read.")
            linked = action_id in action_ids
            if not linked:
                try:
                    step = self._adapter.update(step["id"], {"action_ids": [*action_ids, action_id]}, step["version"])
                except ToolError as exc:
                    if exc.code != "CONFLICT":
                        raise
                    continue  # another write got in first: read again, so nothing of it is lost
            self._write_evidence(
                "link_action",
                step,
                _GATEWAY_ID,
                run_id,
                recovered=linked,
                ref_extra={"action_id": action_id},
                data_extra={"action_id": action_id},
                identity=_GATEWAY_ACTOR,
            )
            return {"item": self._adapter.get(step["id"])}
        _deny("optimistic_lock", "CONFLICT", "the step keeps changing; read it again.")

    def await_approval(self, step_item_id: str, action_id: str, run_id: str) -> dict[str, Any]:
        """Move an in_progress step to awaiting_approval and clear its lease; return ``{"item"}``."""
        _text("action_id", action_id)
        _text("run_id", run_id)
        for _attempt in range(_CLAIM_ATTEMPTS):
            step = self._step_of(step_item_id)
            if step["status"] not in ("in_progress", "awaiting_approval"):
                _deny("transition", "INVALID_STATUS", f"a step in status {step['status']} cannot await approval.")
            linked_ids = [] if step["action_ids"] is None else step["action_ids"]
            if not isinstance(linked_ids, list):
                _deny("input", "SCHEMA_VIOLATION", "the step's action_ids cannot be read.")
            if action_id not in linked_ids:
                _deny("approval", "INVALID_STATUS", "the action is not linked to this step.")
            repeated = step["status"] == "awaiting_approval"
            known = [
                approval
                for approval in self._adapter.search(type="approval", case_id=step["case_id"])
                if approval["action_id"] == action_id
            ]
            # Moving needs a pending approval; an idempotent repeat (nothing moves, only a missing
            # record is added) also works once the human has decided.
            if not known or (not repeated and not any(a["status"] == "pending" for a in known)):
                _deny("approval", "INVALID_STATUS", "the action has no pending approval.")
            if not repeated:
                fields = {"lease": None, "wake_on": None, "wake_at": None}
                try:
                    step = self._adapter.transition(step["id"], "awaiting_approval", step["version"], fields)
                except ToolError as exc:
                    if exc.code != "CONFLICT":
                        raise
                    continue
            try:
                after_version = self.last_move_version(step)
            except Exception as exc:  # the move is stored; only its record is missing
                print(f"evidence not written (await_approval, item {step['id']}): {exc}", file=sys.stderr, flush=True)
                raise ToolError(
                    "INTERNAL_ERROR",
                    "The work item was changed but its evidence could not be written. Do not retry; "
                    "open an exception work item.",
                ) from exc
            self._write_evidence(
                "await_approval",
                step,
                _GATEWAY_ID,
                run_id,
                recovered=repeated,
                ref_extra={"action_id": action_id, "after_version": after_version},
                data_extra={"action_id": action_id},
                identity=_GATEWAY_ACTOR,
            )
            return {"item": self._adapter.get(step["id"])}
        _deny("optimistic_lock", "CONFLICT", "the step keeps changing; read it again.")

    def time_out_wait(
        self, actor: str, run_id: str, step_item_id: str, expected_version: int, summary_md: str
    ) -> dict[str, Any]:
        """Dispatcher-only (D85): open a ``wait_timeout`` exception for a waiting step, then block the step.

        Not a tool. It takes only a service identity and only a step that is ``waiting`` at ``expected_version`` and
        whose process definition declares ``waits_for`` with ``on_timeout: exception``; the exception goes to the role
        the process declares. Whether the time limit has passed is the caller's to know: no time is checked here.
        The exception comes first and is idempotent per wait, so a call that failed before the step was blocked can be
        repeated; if the step changed or the case closed in between, the exception stays open for a person. As with the
        write tools, evidence that cannot be written for a stored change fails the call and is not written later.
        Returns ``{"item", "exception", "created"}``.

        The evidence is at case level (no ``step_id``; ``data.step_id`` names the step), like every record of a service
        identity: no agent tool call caused it, so it is not part of the step's own evidence (rule R5).
        """
        target = self._peek(step_item_id)
        chain_case = (target or {}).get("case_id") or PLATFORM_CASE
        try:
            if not isinstance(actor, str) or actor not in SERVICE_IDENTITIES:
                _deny("identity", "NOT_IN_ROSTER", "only the dispatcher's service identity may time out a wait.")
            _text("run_id", run_id)
            _text("summary_md", summary_md)
            if type(expected_version) is not int:
                _deny("input", "SCHEMA_VIOLATION", "expected_version must be an integer.")
            step = self._step_of(step_item_id)
            case, process = self._case_and_process(step["case_id"])
            self._check_case_open(case["id"])
            if step["status"] != "waiting":
                _deny("transition", "INVALID_STATUS", f"a step in status {step['status']} is not waiting.")
            stale = "the step has changed since it was read; read it again."
            if step["version"] != expected_version:
                _deny("version", "CONFLICT", stale)
            definition = self._definition_of(step) or {}
            owners = {kind["id"]: kind["default_owner_role"] for kind in process["proc"]["exception_types"]}
            if (definition.get("waits_for") or {}).get("on_timeout") != "exception" or _WAIT_TIMEOUT not in owners:
                _deny("transition", "INVALID_STATUS", "the process declares no time limit for this wait.")
            stored = {
                "case_id": case["id"],
                "process_id": case["process_id"],
                "exception_type": _WAIT_TIMEOUT,
                "step_id": step["step_id"],
                "owner_role": owners[_WAIT_TIMEOUT],
                "title": "等待外部回應逾時",
                "summary_md": summary_md,
                "status": _INITIAL_STATUS["exception"],
            }
            key = f"wait-timeout:{step['id']}:{self.last_move_version(step)}"
            opened = self._adapter.create(
                "exception", stored, content_key("tracker.exception", {"case_id": case["id"], "key": key})
            )
            self._write_evidence(
                "create_item",
                {**opened.item, "status": _INITIAL_STATUS["exception"], "outcome": None, "step_id": None},
                actor,
                run_id,
                recovered=not opened.created,
                data_extra={"step_id": step["step_id"]},
            )
            fields = {"lease": None, "wake_on": None, "wake_at": None}
            try:
                moved = self._adapter.transition(
                    step["id"], "blocked", expected_version, fields, require_open_case=True
                )
            except CaseNotOpen:
                _deny("case_status", "INVALID_STATUS", _CASE_NOT_OPEN)
            except ToolError as exc:
                if exc.code != "CONFLICT":
                    raise
                _deny("version", "CONFLICT", stale)
            self._write_evidence(
                "time_out_wait",
                {**moved, "step_id": None},
                actor,
                run_id,
                ref_extra={"version": moved["version"]},
                data_extra={"step_id": step["step_id"], "exception_id": opened.item["id"]},
            )
            return {"item": moved, "exception": opened.item, "created": opened.created}
        except Denied as denied:
            self._record_denial("time_out_wait", denied, actor, run_id, chain_case)
            raise

    @staticmethod
    def last_move_version(step: Mapping[str, Any]) -> int:
        """Version of the step's latest recorded claim or transition (0 if none).

        It is the same for every retry of one wait (comments change the step's version, not this
        value) and grows when the step has been resumed in between, so each wait is one record.
        """
        latest = 0
        for record in chain.read(step["case_id"]):
            if record["kind"] != "work_item_change" or record["data"].get("operation") not in (
                "claim_item",
                "transition_item",
            ):
                continue
            for ref in record["refs"]:
                if ref.get("id") == step["id"]:
                    latest = max(latest, ref.get("version") or ref.get("claimed_version") or 0)
        return latest

    def _step_of(self, step_item_id: Any) -> dict[str, Any]:
        _text("step_item_id", step_item_id)
        step = self._existing(step_item_id)
        if step["type"] != "step" or not _is_text(step["case_id"]):
            _deny("input", "SCHEMA_VIOLATION", "step_item_id does not name a step item.")
        return step

    # --- patch_case_facts --------------------------------------------------------------
    def patch_case_facts(
        self, actor: str, run_id: str, case_id: str, patch: Mapping[str, Any], expected_version: int
    ) -> dict[str, Any]:
        """Merge ``patch`` into the facts of a case; return ``{"case"}``."""
        target = self._peek(case_id)
        chain_case = target["id"] if target and target["type"] == "case" else PLATFORM_CASE
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            case, process = self._case_and_process(case_id)
            self._check_writer(entry, case["process_id"])
            if not isinstance(patch, Mapping):
                _deny("input", "SCHEMA_VIOLATION", "patch must be an object.")
            self._check_version(case, expected_version)
            facts = self._merged_facts(case, process, patch)
            stored = self._guarded_write(lambda: self._adapter.set_facts(case["id"], facts, expected_version))
            self._write_evidence("patch_case_facts", stored, actor, run_id, ref_extra={"version": stored["version"]})
            return {"case": stored}
        except Denied as denied:
            self._record_denial("patch_case_facts", denied, actor, run_id, chain_case)
            raise

    @staticmethod
    def _merged_facts(case: Mapping[str, Any], process: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
        schema = process.get("facts_schema")
        if not schema:
            _deny("facts_schema", "SCHEMA_VIOLATION", "the case's process has no facts schema.")
        try:
            facts = _merge_patch(copy.deepcopy(case["facts"]), copy.deepcopy(patch), schema)
            problems = sorted(
                f"{'/'.join(str(part) for part in error.absolute_path) or '<facts>'}: {error.message}"
                for error in Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(facts)
            )
        except (RecursionError, TypeError, ValueError):
            _deny("facts_schema", "SCHEMA_VIOLATION", "the patch cannot be merged into the facts; fix it.")
        _check_fixed_facts(case["facts"], facts, (process.get("proc") or {}).get("case") or {})
        if problems:
            _deny(
                "facts_schema",
                "SCHEMA_VIOLATION",
                f"the facts would not match the process facts schema: {'; '.join(problems)[:_ECHO_MAX * 3]}.",
            )
        return facts


    # --- add_comment -------------------------------------------------------------------
    def add_comment(self, actor: str, run_id: str, item_id: str, body_md: str) -> dict[str, Any]:
        """Comment on a work item as ``actor``; return ``{"comment_id"}``."""
        target = self._peek(item_id)
        chain_case = (target or {}).get("case_id") or PLATFORM_CASE
        step_id = (target or {}).get("step_id")
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            _text("item_id", item_id)
            item = self._existing(item_id)
            self._check_writer(entry, item["process_id"])
            _text("body_md", body_md)
            comment_id = self._guarded_write(lambda: self._adapter.comment(item_id, body_md, author=actor))
            self._write_evidence(
                "add_comment", item, actor, run_id, ref_extra={"comment_id": comment_id}, data_extra={"comment_id": comment_id}
            )
            return {"comment_id": comment_id}
        except Denied as denied:
            self._record_denial("add_comment", denied, actor, run_id, chain_case, step_id)
            raise

    # --- set_case_status ---------------------------------------------------------------
    def set_case_status(
        self, actor: str, run_id: str, case_id: str, to_status: str, expected_version: int, note: str
    ) -> dict[str, Any]:
        """Move a case to ``to_status`` (orchestrator only); return ``{"case"}`` read after the note.

        Moving an ``on_hold`` case to ``open`` or ``cancelled`` is refused (``held_case``, ``FORBIDDEN_TYPE``,
        XAIOS-371): only a person does that, with ``aios.tools.case``, which does not go through this method.

        Moving an ``open`` case to ``cancelled`` is refused (``cancel_case``, ``FORBIDDEN_TYPE``, XAIOS-372)
        unless a ``done`` step of the case has an outcome whose ``on_outcome`` in the process definition says
        ``case: cancelled``.
        """
        target = self._peek(case_id)
        chain_case = target["id"] if target and target["type"] == "case" else PLATFORM_CASE
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            _text("to_status", to_status)
            _text("note", note)
            case, process = self._case_and_process(case_id)
            self._check_writer(entry, case["process_id"], orchestrator_only=True)
            if to_status not in self._case_transitions.get(case["status"], []):
                _deny("transition", "INVALID_TRANSITION", f"a case that is {case['status']} cannot become {to_status}.")
            if case["status"] == "on_hold":
                _deny(
                    "held_case",
                    "FORBIDDEN_TYPE",
                    "the case is on hold; only a person resumes or cancels a held case. End the run with outcome blocked.",
                )
            self._check_version(case, expected_version)
            if to_status == "closed":
                self._check_closable(case, process)
            if to_status == "cancelled":
                self._check_cancellable(case, process)
            moved = self._guarded_write(lambda: self._adapter.transition(case["id"], to_status, expected_version))
            return {
                "case": self._record_change(
                    "set_case_status", moved, actor, run_id, note, ref_extra={"version": moved["version"]}
                )
            }
        except Denied as denied:
            self._record_denial("set_case_status", denied, actor, run_id, chain_case)
            raise

    def _check_cancellable(self, case: Mapping[str, Any], process: Mapping[str, Any]) -> None:
        """XAIOS-372: an agent cancels only after a ``done`` step had an outcome the definition says cancels.

        Fail closed: a missing or malformed step, outcome or definition does not allow the cancellation.
        """
        for item in self._adapter.search(type="step", case_id=case["id"]):
            outcome = item.get("outcome")
            if item.get("status") != "done" or not _is_text(outcome):
                continue
            definition: Any = process["steps"].get(item.get("step_id"))
            for key in ("on_outcome", outcome, "case"):
                definition = definition.get(key) if isinstance(definition, Mapping) else None
            if definition == "cancelled":
                return
        _deny(
            "cancel_case",
            "FORBIDDEN_TYPE",
            "the process declares no outcome of this case's done steps that cancels it; "
            "open an exception and let a person decide.",
        )

    def _check_closable(self, case: Mapping[str, Any], process: Mapping[str, Any]) -> None:
        steps = self._adapter.search(type="step", case_id=case["id"])
        open_items = [
            f"step {step_id} has no work item"
            for step_id in process["steps"]
            if not any(item["step_id"] == step_id for item in steps)
        ]
        open_items += [
            f"step {item['step_id']} is {item['status']}"
            for item in steps
            if not (item["status"] == "done" or (item["status"] == "cancelled" and item["outcome"] == "skipped"))
        ]
        approvals = self._adapter.search(type="approval", status=["pending"], case_id=case["id"])
        open_items += [f"approval {item['id']} is pending" for item in approvals]
        exceptions = self._adapter.search(type="exception", status=["open"], case_id=case["id"])
        open_items += [f"exception {item['id']} is open" for item in exceptions]
        if open_items:
            _deny("close", "OPEN_ITEMS_REMAIN", f"the case cannot be closed yet: {'; '.join(open_items)}.")
        self._check_evidence_complete(case, process)

    def _check_evidence_complete(self, case: Mapping[str, Any], process: Mapping[str, Any]) -> None:
        """D64: every step, skipped ones included, must pass the completeness check (CHAIN, R1..R7).

        The current run's spool is folded into the chains first so the last tool_call records count.
        Sources that are not wired, cannot be read or a broken chain refuse the close (fail closed).
        """
        if self._evidence_sources is None:
            _deny("close", "OPEN_ITEMS_REMAIN", "the case cannot be closed: its evidence completeness cannot be checked (no sources).")
        step_source, action_source = self._evidence_sources
        gaps: list[str] = []
        try:
            spool.ingest(get_context().run_id, final=False)
            for step_id in process["steps"]:
                result = completeness.check_step(
                    case["id"], step_id, tracker=step_source, gateway=action_source, processes=self._processes
                )
                gaps += [f"step {step_id}: {rule} {message}" for rule, message in result.missing]
                if not result.complete and not result.missing:
                    gaps.append(f"step {step_id}: not complete")
        except Exception as exc:  # noqa: BLE001 - any failure to check refuses the close
            _deny("close", "OPEN_ITEMS_REMAIN", f"the case cannot be closed: its evidence completeness cannot be checked ({type(exc).__name__}: {exc}).")
        if gaps:
            _deny("close", "OPEN_ITEMS_REMAIN", f"the case cannot be closed yet, evidence is incomplete: {'; '.join(gaps)}.")

    # --- transition_item ---------------------------------------------------------------
    def transition_item(
        self,
        actor: str,
        run_id: str,
        item_id: str,
        to_status: str,
        expected_version: int,
        outcome: str | None = None,
        wake_on: list[str] | None = None,
        wake_at: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Move a step to ``to_status``; return ``{"item"}``. ``note`` is required.

        ``outcome`` is stored as given; a move without it clears the outcome of an earlier move.
        """
        target = self._peek(item_id)
        chain_case = (target or {}).get("case_id") or PLATFORM_CASE
        step_id = (target or {}).get("step_id")
        try:
            entry = self._identify(actor)
            _text("run_id", run_id)
            _text("item_id", item_id)
            _text("to_status", to_status)
            if type(expected_version) is not int:
                _deny("input", "SCHEMA_VIOLATION", "expected_version must be an integer.")
            _text("note", note)
            if outcome is not None:
                _text("outcome", outcome)
            _check_wake_fields(to_status, wake_on, wake_at)
            if to_status == "awaiting_approval":
                # D42: refused for every caller before anything about the item is read, so the answer
                # never depends on (or reveals) its status, lease or linked actions.
                _deny(
                    "actor",
                    "FORBIDDEN_TYPE",
                    "no agent may move a step to awaiting_approval: only the gateway does, when it holds the "
                    "step for an approval. To stop, move the step to waiting, or open an exception and block it.",
                )
            item = self._existing(item_id)
            if item["type"] != "step":
                _deny("type_restriction", "FORBIDDEN_TYPE", f"agents cannot transition {item['type']} items.")
            stale = "the item has changed since you read it; call get_case and decide again."
            if item["version"] != expected_version:
                _deny("version", "CONFLICT", stale)
            if to_status not in self._transitions.get(item["status"], ()):
                _deny("transition", "INVALID_TRANSITION", f"a step in status {item['status']} cannot move there.")
            self._check_mover(actor, entry, item, to_status, outcome)
            if outcome == "skipped":
                self._check_skip(item, to_status)
            if wake_on:
                self._check_wake_events(item, wake_on)
            if to_status == "done":
                self._check_completion(item)
            # The outcome belongs to this move only: one left from an earlier round (a rejected approval, say) must
            # not count when the step is done later (XAIOS-372, _check_cancellable).
            fields = {"lease": None, "outcome": outcome, "wake_on": wake_on, "wake_at": wake_at}
            try:
                moved = self._adapter.transition(item_id, to_status, expected_version, fields)
            except ToolError as exc:
                if exc.code != "CONFLICT":
                    raise
                _deny("version", "CONFLICT", stale)
            return {"item": self._record_change("transition_item", moved, actor, run_id, note)}
        except Denied as denied:
            self._record_denial("transition_item", denied, actor, run_id, chain_case, step_id)
            raise

    def _check_mover(
        self, actor: str, entry: Mapping[str, Any], item: Mapping[str, Any], to_status: str, outcome: str | None
    ) -> None:
        move = (item["status"], to_status)
        same_process = entry.get("process_id") == item["process_id"]
        if entry.get("kind") == "agents" and same_process and entry.get("role") == item["role"]:
            if move in _RESUMES:
                return
            # A lease only counts on an in_progress step (D35).
            expiry = _lease_expiry(item["lease"]) if item["status"] == "in_progress" else None
            if expiry is not None and item["lease"].get("holder") == actor and clock.now() <= expiry:
                return
        elif entry.get("kind") == "orchestrators" and same_process:
            if move == ("ready", "cancelled") and outcome == "skipped":
                return
            if move == ("blocked", "ready") and self._exceptions_resolved(item):
                return
        _deny(
            "actor",
            "FORBIDDEN_TYPE",
            "you may not make this move: a role agent needs its own valid lease on the step (claim_item); "
            "the orchestrator only skips a ready step or reopens a blocked one whose exceptions are resolved.",
        )

    def _exceptions_resolved(self, item: Mapping[str, Any]) -> bool:
        """At least one exception names this step of this case, and every one is resolved."""
        if not item["case_id"] or not item["step_id"]:
            return False
        found = [
            exception
            for exception in self._adapter.search(type="exception", case_id=item["case_id"])
            if exception["step_id"] == item["step_id"]
        ]
        return bool(found) and all(exception["status"] == "resolved" for exception in found)

    def _definition_of(self, item: Mapping[str, Any]) -> Mapping[str, Any] | None:
        return self._processes.get(item["process_id"], {}).get("steps", {}).get(item["step_id"])

    def _case_facts(self, case_id: Any) -> Mapping[str, Any]:
        """The facts as the tracker stores them; ``{}`` when there is no readable case."""
        if not _is_text(case_id):
            return {}
        try:
            facts = self._adapter.get(case_id).get("facts")
        except ToolError as exc:
            if exc.code != "SCHEMA_VIOLATION":
                raise
            return {}
        return facts if isinstance(facts, Mapping) else {}

    def _check_skip(self, item: Mapping[str, Any], to_status: str) -> None:
        condition = (self._definition_of(item) or {}).get("skip_when")
        holds = False
        if (item["status"], to_status) == ("ready", "cancelled") and condition is not None:
            facts = {"case": self._case_facts(item["case_id"])}
            try:
                self._confirm_with_erp(condition, facts, item["case_id"])  # D51: the ERP must agree with the facts first
                plain = {mode: [{k: v for k, v in c.items() if k != "erp_check"} for c in clauses]
                         for mode, clauses in condition.items()}
                holds = conditions.evaluate(plain, facts, on_missing=False, rules=self._business_rules).result
            except (conditions.ConditionError, _ErpDisagrees) as exc:
                print(f"skip_when not evaluated (item {item['id']}): {exc}", file=sys.stderr, flush=True)
        if not holds:
            _deny("skip", "INVALID_TRANSITION", "this step may not be skipped; carry it out.")

    def _confirm_with_erp(self, condition: Any, facts: Mapping[str, Any], case_id: str) -> None:
        """Every clause's ``erp_check`` is read from the ERP and must equal the case fact (D51); else ``_ErpDisagrees``."""
        if not isinstance(condition, Mapping) or len(condition) != 1:
            raise _ErpDisagrees("the condition is malformed")
        for clauses in condition.values():
            for clause in clauses if isinstance(clauses, list) else ():
                self._confirm_clause(clause, facts, case_id)

    def _confirm_clause(self, clause: Any, facts: Mapping[str, Any], case_id: str) -> None:
        check = clause.get("erp_check") if isinstance(clause, Mapping) else None
        if not isinstance(check, Mapping) or self._erp_read is None:
            raise _ErpDisagrees("no erp_check is declared or no ERP is available")
        fact = _dig(facts, str(clause["fact"]).split("."))
        found = self._read_erp_field(check, facts, case_id)
        if not _same(found, fact):
            raise _ErpDisagrees(f"{clause['fact']} is {fact!r} in the case but {found!r} in the ERP")

    def _read_erp_field(self, check: Mapping[str, Any], facts: Mapping[str, Any], case_id: str) -> Any:
        """Read-only ERP lookup of one ``erp_check``-shaped check; the value at its field, ``None`` when absent."""
        if self._erp_read is None:
            raise _ErpDisagrees("no ERP is available")
        args = {}
        for name, value in (check.get("args") or {}).items():
            args[name] = _dig(facts, str(value["fact"]).split(".")) if isinstance(value, Mapping) else value
            if args[name] is None:
                raise _ErpDisagrees(f"argument {name} of {check.get('read')} is not a case fact yet")
        if check.get("read") in _CASE_SCOPED_ERP_READS:
            args["case_id"] = case_id  # the item's own case: an agent-written close run id of another case is refused
        try:
            answer = self._erp_read(str(check.get("read")), args)
        except Exception as exc:  # an unreadable ERP fails closed
            raise _ErpDisagrees(f"{check.get('read')} failed: {exc!r}") from exc
        return _dig(answer if "error" not in answer else {}, str(check.get("field")).split("."))

    def _check_wake_events(self, item: Mapping[str, Any], wake_on: list[str]) -> None:
        declared = ((self._definition_of(item) or {}).get("waits_for") or {}).get("events", [])
        if not set(wake_on) <= set(declared):
            _deny(
                "waiting",
                "INVALID_TRANSITION",
                f"wake_on may only name these events: {', '.join(declared) or '(none)'}.",
            )

    def _check_completion(self, item: Mapping[str, Any]) -> None:
        def missing_evidence(message: str) -> NoReturn:
            _deny("completion", "EXIT_CRITERIA_EVIDENCE_MISSING", message)

        # Only an unset field means "no actions"; any other non-list is corrupt, falsy or not.
        action_ids = [] if item["action_ids"] is None else item["action_ids"]
        if not isinstance(action_ids, list):
            missing_evidence("the step's action_ids cannot be read.")
        states = [self._state_of(action_id) for action_id in action_ids]
        unsettled = any(state != "verified" and state not in _IGNORED_ACTION_STATES for state in states)
        if unsettled or (states and "verified" not in states):
            missing_evidence("the step's actions are not verified; check each with get_action, or open an exception.")
        process = self._processes.get(item["process_id"], {}).get("proc", {})
        # D63: such a process (R2R) needs a verified action even on a step with no action_ids; the type is not checked.
        if process.get("steps_require_verified_action") and "verified" not in states:
            missing_evidence("every step of this process needs at least one verified action and this one has none; "
                             "carry out the step's action and check it with get_action, or open an exception.")
        definition = self._definition_of(item)
        if definition is None:
            missing_evidence("the step has no definition in its process.")
        facts = self._case_facts(item["case_id"])
        absent = [
            path for path in definition["produces_facts"] if not self._has_fact(item["process_id"], facts, path)
        ]
        if absent:
            missing_evidence(f"record these case facts first: {', '.join(absent)}.")
        for check in definition.get("complete_check") or []:  # D70: the ERP must agree before the step completes
            label = f"{check.get('read')} {check.get('field')}"
            expected = item["case_id"] if check.get("equals_case_id") else check.get("equals")
            try:
                found = self._read_erp_field(check, {"case": facts}, item["case_id"])
            except _ErpDisagrees as exc:
                missing_evidence(f"the ERP check {label} could not be made ({exc}); the step cannot complete.")
            if not _same(found, expected):
                missing_evidence(f"the ERP check {label} failed: expected {expected!r}, the ERP has {found!r}.")

    def _state_of(self, action_id: Any) -> str | None:
        """The gateway's state of an action; None (unverified) when it cannot be told."""
        if self._action_state is None:
            return None
        try:
            state = self._action_state(action_id)
        except Exception as exc:  # noqa: BLE001 - whatever goes wrong, the action is not verified
            print(f"action state not read ({_echo(action_id)}): {exc}", file=sys.stderr, flush=True)
            return None
        return state if isinstance(state, str) else None

    def _has_fact(self, process_id: str, facts: Mapping[str, Any], path: str) -> bool:
        group, _, name = path.partition(".")
        values = facts.get(group)
        if not isinstance(values, Mapping) or name not in values:
            return False
        if values[name] is not None:
            return True
        schema = self._facts_schemas[process_id]["properties"][group]["properties"][name]
        return Draft202012Validator(schema).is_valid(None)

    # --- read tools --------------------------------------------------------------------
    def get_case(self, case_id: str) -> dict[str, Any]:
        """Everything about a case at once (tracker-service.md section 4).

        Return ``case``, ``steps``, ``open_approvals``, ``open_exceptions`` and
        ``recent_human_comments`` (the newest 20 comments of the case's items whose author is not
        a roster agent, oldest first).
        """
        _text("case_id", case_id)
        case = self._existing(case_id)
        if case["type"] != "case":
            _deny("input", "SCHEMA_VIOLATION", "case_id does not name a case item.")
        items = self._adapter.search(case_id=case_id)
        approvals = [self._present(item, "get_case") for item in items if item["type"] == "approval"]
        memo: dict[str, bool] = {}
        humans = [
            comment
            for item in [case, *(i for i in items if i["id"] != case_id)]  # a case's case_id is its own id
            for comment in self._adapter.get_comments(item["id"])
            if comment["author"] not in self._roster
        ]
        humans.sort(key=lambda comment: comment["created_at"])  # stable: ties keep the store's order
        return {
            "case": {
                **{name: case[name] for name in ("id", "status", "process_id", "version")},
                "facts": self._wrapped_facts(case["facts"]),
            },
            "steps": [{name: item[name] for name in _STEP_VIEW} for item in items if item["type"] == "step"],
            "open_approvals": [
                {name: item[name] for name in (*_APPROVAL_VIEW, "invalid_decision") if name in item}
                for item in approvals
                if item["status"] == "pending"
            ],
            "open_exceptions": [
                {name: item[name] for name in _EXCEPTION_VIEW}
                for item in items
                if item["type"] == "exception" and item["status"] == "open"
            ],
            "recent_human_comments": [
                {"item_id": c["item_id"], "author": c["author"], "body": self._body(c, memo)}
                for c in humans[-_RECENT_COMMENTS:]
            ],
        }

    def get_item(self, item_id: str) -> dict[str, Any]:
        """One work item and its comments; return ``{"item", "comments"}``."""
        _text("item_id", item_id)
        item = self._existing(item_id)
        memo: dict[str, bool] = {}
        comments = [{**comment, "body": self._body(comment, memo)} for comment in self._adapter.get_comments(item_id)]
        return {"item": self._present(item, "get_item"), "comments": comments}

    def search_items(
        self,
        type: str,
        status: list[str],
        case_id: str | None = None,
        role: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Items of ``type`` in any of ``status``, oldest first; return ``{"items"}``.

        ``limit`` defaults to 50 and is capped at 200 (technical bounds, not business thresholds);
        a limit that is not a positive integer is a ``SCHEMA_VIOLATION``.
        """
        _text("type", type)
        if not isinstance(status, list) or not all(_is_text(value) for value in status):
            _deny("input", "SCHEMA_VIOLATION", "status must be a list of status names.")
        for name, value in (("case_id", case_id), ("role", role)):
            if value is not None:
                _text(name, value)
        if limit is None:
            limit = _SEARCH_DEFAULT
        elif isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            _deny("input", "SCHEMA_VIOLATION", "limit must be a positive integer.")
        found = self._adapter.search(type=type, status=status, case_id=case_id, role=role)
        return {"items": [self._present(item, "search_items") for item in found[: min(limit, _SEARCH_MAX)]]}

    @staticmethod
    def _wrapped_facts(facts: Any) -> Any:
        """A copy of the facts whose ``inquiry.raw_text`` (customer text) is marked untrusted."""
        shown = copy.deepcopy(facts)
        inquiry = shown.get("inquiry") if isinstance(shown, dict) else None
        if isinstance(inquiry, dict) and "raw_text" in inquiry:
            inquiry["raw_text"] = {"untrusted": inquiry["raw_text"]}
        return shown

    def _is_internal(self, author: Any, memo: dict[str, bool]) -> bool:
        """A roster agent or a known person; anyone else, or anything unreadable, is external."""
        if not isinstance(author, str):
            return False
        if author in self._roster:
            return True
        if author not in memo:
            try:
                memo[author] = bool(self._adapter.resolve_human(author))
            except ToolError as exc:  # wrapping too much is the safe error
                print(f"author not resolved ({_echo(author)}): {exc}", file=sys.stderr, flush=True)
                memo[author] = False
        return memo[author]

    def _body(self, comment: Mapping[str, Any], memo: dict[str, bool]) -> Any:
        body = comment["body"]
        return body if self._is_internal(comment["author"], memo) else {"untrusted": body}

    def _present(self, item: dict[str, Any], tool: str) -> dict[str, Any]:
        """The item as a reader sees it: customer text marked, a bad decision shown as pending."""
        if item["type"] == "case":
            return {**item, "facts": self._wrapped_facts(item["facts"])}
        if item["type"] == "approval":
            return self._checked_decision(item, tool)
        return item

    def invalid_decision_reason(self, approval: Mapping[str, Any]) -> str | None:
        """:func:`invalid_decision_reason` with this layer's roster and adapter; writes nothing."""
        return invalid_decision_reason(approval, self._roster, self._adapter.resolve_human)

    def _checked_decision(self, approval: dict[str, Any], tool: str) -> dict[str, Any]:
        reason = self.invalid_decision_reason(approval)
        if reason is None:
            return approval
        self._record_invalid_decision(approval, tool, reason)
        note = {"reason": reason, "stored_status": approval["status"], "decided_by": _echo(approval["decided_by"])}
        return {**approval, "status": "pending", "invalid_decision": note}

    @staticmethod
    def _record_invalid_decision(approval: Mapping[str, Any], tool: str, reason: str) -> None:
        """The only write a read makes; a failure is only logged."""
        try:
            record_invalid_decision(approval, tool, reason)
        except Exception as exc:  # noqa: BLE001 - the reader still gets the safe (pending) answer
            print(f"guard_denial not written (invalid_decision, {approval['id']}): {exc}", file=sys.stderr, flush=True)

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

    @staticmethod
    def _check_writer(entry: Mapping[str, Any], process_id: Any, *, orchestrator_only: bool = False) -> None:
        kinds = ("orchestrators",) if orchestrator_only else ("orchestrators", "agents")
        if entry.get("kind") not in kinds or entry.get("process_id") != process_id or process_id is None:
            who = "the orchestrator" if orchestrator_only else "agents"
            _deny("writer", "FORBIDDEN_TYPE", f"only {who} of the item's process may write here.")

    @staticmethod
    def _check_version(case: Mapping[str, Any], expected_version: Any) -> None:
        if type(expected_version) is not int:
            _deny("input", "SCHEMA_VIOLATION", "expected_version must be an integer.")
        if case["version"] != expected_version:
            _deny(
                "optimistic_lock",
                "CONFLICT",
                f"the case is at version {case['version']}, not {expected_version}; read it again.",
            )

    @staticmethod
    def _guarded_write(write: Callable[[], _T]) -> _T:
        """Run one adapter write; a stale version or a refused value becomes a recorded refusal."""
        try:
            return write()
        except ToolError as exc:
            if exc.code == "CONFLICT":
                _deny("optimistic_lock", "CONFLICT", "the item changed meanwhile; read it again.")
            if exc.code == "SCHEMA_VIOLATION":
                _deny("input", "SCHEMA_VIOLATION", str(exc))
            raise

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
                _CASE_NOT_OPEN,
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
        self,
        operation: str,
        item: Mapping[str, Any],
        actor: str,
        run_id: str,
        note: str | None = None,
        *,
        ref_extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """After the item was written: evidence, then the comment; return the item read again."""
        self._write_evidence(operation, item, actor, run_id, ref_extra=ref_extra)
        if note is not None:
            self._adapter.comment(item["id"], note, author=actor)
        return self._adapter.get(item["id"])

    @staticmethod
    def _write_evidence(
        operation: str,
        item: Mapping[str, Any],
        actor: str,
        run_id: str,
        *,
        recovered: bool = False,
        ref_extra: Mapping[str, Any] | None = None,
        data_extra: Mapping[str, Any] | None = None,
        identity: Mapping[str, Any] | None = None,
        chain_case: str | None = None,
    ) -> None:
        """Put the records of ``operation`` on the case's chain (or ``chain_case``), skipping those there."""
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
        data.update(data_extra or {})
        # What makes a record "the same one": item and operation; for a claim the lease (which
        # later comments do not change), for a transition the version it wrote. A case can be
        # patched, moved or commented many times: those writes add the version they produced
        # (or the comment id), so that each one is its own record.
        ref = {"type": "work_item", "id": item["id"], "operation": operation, **(ref_extra or {})}
        if operation == "claim_item" and item.get("lease"):
            ref["lease_expires_at"] = item["lease"]["expires_at"]
            if "claimed_version" in item["lease"]:
                ref["claimed_version"] = item["lease"]["claimed_version"]
        if operation == "transition_item":
            ref["version"] = item["version"]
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
                chain_case or item["case_id"],
                [
                    {
                        "kind": kind,
                        "actor": dict(identity) if identity is not None else _agent(actor),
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
