"""Checks that run before ``simulate_action`` computes anything (gateway.md section 2, steps 1-2).

:func:`check_simulation` returns the step work item, or raises and creates nothing. It never
touches the ERP adapter or the action store, and calls no function of an action module.

The checks run in this order; the first that fails decides the answer:

====================  ==================  ====================================================
rule                  code                refused when
====================  ==================  ====================================================
``identity``          NOT_IN_ROSTER       the actor is not in the roster
``unknown_action``    UNKNOWN_ACTION      the action type is not in the action catalog
``grant``             NOT_IN_ROSTER       the roster does not grant the actor this action
``step_claim``        STEP_NOT_CLAIMED    no such step of this case in progress under a live
                                          lease held by the actor
``step_actions``      SCHEMA_VIOLATION    the action is not in the step's ``actions`` list
``input``             SCHEMA_VIOLATION    an input or the payload is malformed
====================  ==================  ====================================================

An input a rule needs as a key (actor, action type, case id, step id) that is not a non-blank
string is refused as ``input`` at that point.

The payload must be a JSON object with every field the action catalog lists under ``payload``.
An action module ``aios.gateway.actions.<action type with "." as "_">`` may add a JSON Schema
(draft 2020-12) as ``PAYLOAD_SCHEMA``; the payload must satisfy it too.

Every refusal appends one ``guard_denial`` record (``data``: ``tool``, ``rule``, ``code``,
``actor``, ``run_id``) to the case's chain, or to ``_platform`` when ``case_id`` names no
case; the refusal stands even if the record cannot be written. A failure that is not a
refusal (the tracker cannot be read, a module is broken) is raised as it is, or as
``INTERNAL_ERROR``: nothing is ever let through.

The step and its lease are read from the tracker on every call.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Mapping
from datetime import datetime
from typing import Any, NoReturn, Protocol

from jsonschema import Draft202012Validator

from aios.common import clock
from aios.common.errors import ToolError
from aios.common.ids import canonical_json
from aios.evidence import chain

__all__ = ["Denied", "TrackerRules", "check_simulation", "hold_step", "link_step", "open_approval"]

TOOL = "simulate_action"
PLATFORM_CASE = "_platform"
_ECHO_MAX = 200  # how much of a caller's actor / run_id is copied into a denial record
# What the tracker answers for an id that names no item.
_NO_SUCH_ITEM = frozenset({"NOT_FOUND", "SCHEMA_VIOLATION"})


class TrackerRules(Protocol):
    """Injection point for the in-process tracker rules layer."""

    def get_item(self, item_id: str) -> Mapping[str, Any]:
        """``get_item`` of contracts/tracker.tools.yaml: ``{"item", "comments"}``."""
        ...

    # Gateway-only internals (T06-4a), not tools; the gateway calls them from T06-4c on.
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
    ) -> Mapping[str, Any]: ...

    def link_action(self, step_item_id: str, action_id: str, run_id: str) -> Mapping[str, Any]: ...

    def decider_holds_role(self, decider: Any, role: Any) -> bool:
        """Is ``decider`` a human (not an agent service account) who holds ``role``? (T06-5, execute_action)"""
        ...

    def await_approval(self, step_item_id: str, action_id: str, run_id: str) -> Mapping[str, Any]: ...

    def expire_approval(self, action_id: str, run_id: str) -> Mapping[str, Any]:
        """Move the pending approval of a cancelled action to ``expired`` (never to any other status)."""
        ...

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
    ) -> Mapping[str, Any]:
        """Open one exception item per ``key`` on the case (XAIOS-229, D56 (4); XAIOS-250).

        ``evidence_case`` names another chain for the item's records (default: the case's own).
        """
        ...


def link_step(tracker: TrackerRules, step_item_id: str, action_id: str, run_id: str) -> Mapping[str, Any]:
    """The gateway's one way to call the tracker internals; they live behind this module on purpose.

    ``run_id`` is the calling agent's, passed unchanged: the tracker evidence then has a ``tool_call``
    of the same run (completeness R5). Only the gateway holds a tracker with these internals.
    """
    return tracker.link_action(step_item_id, action_id, run_id)


def open_approval(
    tracker: TrackerRules,
    *,
    action_id: str,
    case_id: str,
    step_item_id: str,
    approver_role: str,
    payload_hash: str,
    title: str,
    summary_md: str,
    run_id: str,
) -> Mapping[str, Any]:
    """The gateway's one way to ask the tracker for the approval item of an action (see ``link_step``).

    Repeating it for the same ``action_id`` returns the item that exists; it never makes a second one.
    Returns ``{"item", "created"}``.
    """
    return tracker.create_approval(
        action_id, case_id, step_item_id, approver_role, payload_hash, title, summary_md, run_id
    )


def hold_step(tracker: TrackerRules, step_item_id: str, action_id: str, run_id: str) -> Mapping[str, Any]:
    """The gateway's one way to park a step while its action waits for a person (see ``link_step``).

    The step must be linked to the action and the action must have a pending approval; the step's
    lease is cleared. A repeat for a step that is already parked changes nothing.
    """
    return tracker.await_approval(step_item_id, action_id, run_id)


class Denied(ToolError):
    """A call refused by a rule; ``rule`` names the row of the table above."""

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


def _read_item(tracker: TrackerRules, item_id: str) -> Mapping[str, Any] | None:
    """The item, or None if there is none; any other failure is raised."""
    try:
        return tracker.get_item(item_id)["item"]
    except ToolError as exc:
        if exc.code in _NO_SUCH_ITEM:
            return None
        raise


CLOSED_CASE_STATUSES = frozenset({"cancelled", "closed"})


def _closed_case_status(tracker: TrackerRules, case_id: str) -> str | None:
    """D74: the status of the action's case if it is ``cancelled`` or ``closed``, else ``None``.

    Any failure of the read (``TRACKER_UNAVAILABLE`` included) is raised, never swallowed, and a reply that
    is not the case item is a fault: the call must not go on without knowing the status.
    """
    item = tracker.get_item(case_id)["item"]
    if not isinstance(item, Mapping) or item.get("type") != "case" or item.get("id") != case_id:
        raise TypeError("the tracker did not return the case work item")
    status = item.get("status")
    return status if status in CLOSED_CASE_STATUSES else None


def _check_step(tracker: TrackerRules, actor: str, case_id: str, step_item_id: str) -> Mapping[str, Any]:
    def refuse(reason: str) -> NoReturn:
        _deny(
            "step_claim",
            "STEP_NOT_CLAIMED",
            f"{reason}. Claim your own step of this case with claim_item, then simulate again.",
        )

    item = _read_item(tracker, step_item_id)
    if item is None:
        refuse("there is no such step work item")
    if item["type"] != "step":
        refuse("step_item_id does not name a step work item")
    if item["case_id"] != case_id:
        refuse("the step does not belong to this case")
    if item["status"] != "in_progress":
        refuse("the step is not in progress")
    lease = item["lease"]
    if not isinstance(lease, Mapping) or lease.get("holder") != actor:
        refuse("you do not hold the lease on this step")
    try:
        expiry = datetime.fromisoformat(lease["expires_at"])
    except (KeyError, TypeError, ValueError):
        expiry = None
    # The same boundary as claim_item: a lease can be taken over only after its expiry.
    if expiry is None or expiry.tzinfo is None or clock.now() > expiry:
        refuse("your lease on this step has expired")
    return item


def _module_schema(action_type: str) -> Any:
    """``PAYLOAD_SCHEMA`` of the action's module, or None if there is no module or no schema."""
    name = f"aios.gateway.actions.{action_type.replace('.', '_')}"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:  # the module exists but one of its imports does not
            raise
        return None
    return getattr(module, "PAYLOAD_SCHEMA", None)


def _check_payload(action_type: str, required: list[str], payload: Any) -> None:
    def refuse(reason: str) -> NoReturn:
        _deny("input", "SCHEMA_VIOLATION", f"{reason}. Correct the payload and simulate again.")

    if not isinstance(payload, dict):
        refuse("payload must be a JSON object")
    try:
        canonical_json(payload).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        refuse("payload holds a value that is not valid JSON (for example NaN or Infinity)")
    missing = [name for name in required if name not in payload]
    if missing:
        refuse(f"payload of {action_type} lacks: {', '.join(missing)}")
    schema = _module_schema(action_type)
    if schema is None:
        return
    Draft202012Validator.check_schema(schema)  # a broken schema must not let anything through
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=lambda e: list(map(str, e.path)))
    if errors:
        # Only where and which keyword: the message of jsonschema repeats the caller's values.
        where = "/".join(_echo(str(part)) for part in errors[0].path) or "(payload)"
        refuse(f"payload of {action_type} does not match its structure at {where} ({errors[0].validator})")


def _check(
    tracker: TrackerRules,
    roster: Mapping[str, Mapping[str, Any]],
    processes: Mapping[str, Mapping[str, Any]],
    actor: Any,
    run_id: Any,
    case_id: Any,
    step_item_id: Any,
    action_type: Any,
    payload: Any,
) -> Mapping[str, Any]:
    _text("actor", actor)
    if actor not in roster:
        _deny("identity", "NOT_IN_ROSTER", "actor is not a registered agent in the roster; use your own agent id.")
    _text("action_type", action_type)
    if not any(action_type in process["actions"] for process in processes.values()):
        _deny("unknown_action", "UNKNOWN_ACTION", "action_type is not in the action catalog; see list_actions.")
    if action_type not in roster[actor]["actions"]:
        _deny("grant", "NOT_IN_ROSTER", f"the roster does not grant you {action_type}; see list_actions.")
    _text("case_id", case_id)
    _text("step_item_id", step_item_id)
    step = _check_step(tracker, actor, case_id, step_item_id)
    process = processes.get(step["process_id"])
    definition = process["steps"].get(step["step_id"]) if process else None
    if definition is None or action_type not in definition["actions"]:
        _deny(
            "step_actions",
            "SCHEMA_VIOLATION",
            f"{action_type} is not one of the actions of this process step. Do not use another step for it; "
            "if the step cannot be completed with its own actions, open an exception work item.",
        )
    _text("run_id", run_id)
    _check_payload(action_type, process["actions"][action_type]["payload"], payload)
    return step


def _record_denial(
    tracker: TrackerRules, denied: Denied, actor: Any, run_id: Any, case_id: Any, step_item_id: Any
) -> None:
    def peek(item_id: Any) -> Mapping[str, Any] | None:
        """Best-effort read, only to know where the refusal belongs."""
        if not _is_text(item_id):
            return None
        try:
            return _read_item(tracker, item_id)
        except Exception:  # noqa: BLE001 - an unreadable tracker must not undo the refusal
            return None

    try:
        case = peek(case_id)
        chain_case = case["id"] if case and case["type"] == "case" else PLATFORM_CASE
        step = peek(step_item_id)
        step_id = step.get("step_id") if step and step.get("case_id") == chain_case else None
        chain.append(
            chain_case,
            "guard_denial",
            {"type": "agent", "id": _echo(actor)},
            f"{TOOL} refused by rule {denied.rule}: {denied.code}",
            data={
                "tool": TOOL,
                "rule": denied.rule,
                "code": denied.code,
                "actor": _echo(actor),
                "run_id": _echo(run_id),
            },
            step_id=step_id,
        )
    except Exception as exc:  # noqa: BLE001 - the refusal must reach the caller whatever happens
        print(
            f"guard_denial evidence not written ({TOOL}, {denied.rule}, {denied.code}): {exc}",
            file=sys.stderr,
            flush=True,
        )


def check_simulation(
    *,
    tracker: TrackerRules,
    roster: Mapping[str, Mapping[str, Any]],
    processes: Mapping[str, Mapping[str, Any]],
    actor: Any,
    run_id: Any,
    case_id: Any,
    step_item_id: Any,
    action_type: Any,
    payload: Any,
) -> Mapping[str, Any]:
    """Run every pre-check of one ``simulate_action`` call; return the step work item."""
    try:
        return _check(
            tracker, roster, processes, actor, run_id, case_id, step_item_id, action_type, payload
        )
    except Denied as denied:
        _record_denial(tracker, denied, actor, run_id, case_id, step_item_id)
        raise
    except ToolError:
        raise
    except Exception as exc:
        print(f"{TOOL} pre-check failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise ToolError(
            "INTERNAL_ERROR",
            "The gateway could not check this call, so nothing was simulated. Open an exception work item.",
        ) from exc
