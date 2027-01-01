"""Checks that run before ``submit_action`` changes any state (gateway.md section 3, XAIOS-61).

:func:`check_submission` returns the action record when the call may go on, or raises. A call
that passes writes nothing. The only state change is :func:`expire_request`, which turns a
``simulated`` request older than :data:`SIMULATION_MAX_AGE` into ``expired``.

``Gateway.precheck_submission`` first calls ``check_not_suspended`` (``SUSPENDED``, no
``guard_denial``). Step 0 (D74), once the record is loaded and before rule 3: a ``cancelled`` or ``closed``
case is ``INVALID_STATUS`` (rule ``case_status``, ``case_status`` in the data); ``TRACKER_UNAVAILABLE`` of that
read is passed on. Then the first rule that fails decides:

====  =====================  ===================  ==============================================
 #    rule                   code                 refused when
====  =====================  ===================  ==============================================
 1    ``input``              SCHEMA_VIOLATION     actor, run_id, action_id or rationale is not a
                                                  non-blank string
 2    ``exists``             NOT_SIMULATED        the store has no such action_id
 3    ``actor``              ACTOR_MISMATCH       actor is not the one who simulated it
 4    ``state``              NOT_SIMULATED        the state is not ``simulated``
 4b   ``state``              SIMULATION_EXPIRED   the state is ``expired`` (record unchanged)
 5    ``age``                SIMULATION_EXPIRED   more than 60 minutes old (exactly 60:00 is fine);
                                                  the request is expired first
 6    ``step_claim``         STEP_NOT_CLAIMED     the step is not in progress under the actor's
                                                  live lease in the same case
 7    ``autonomy``           AUTONOMY_LEVEL       ``agent_may_submit`` of the effective level is
                                                  false, or the downgrade state is unreadable
 8    ``separation_of_duties``  SEPARATION_OF_DUTIES  the actor already has a request of a listed
                                                  action type in this case, in any state; or
                                                  (XAIOS-335, see below) produced a document
                                                  this action takes, or its producer is unknown
====  =====================  ===================  ==============================================

Rule 8 across cases (XAIOS-335): an action module may offer ``produced_elsewhere(payload, erp)``, the documents the
action takes that another action produced, as ``(action type, document id)``, or ``None`` when they cannot be listed
completely (only ``journal_batch.post``: the journals its parked reversals reverse). The producer is every record of
the gateway's own store, of any case and in any state, of that action type whose ``execution.erp_refs.document_id``
is the document; nothing of the ERP rows or from an agent counts. Refused when the actor is a producer
(``guard_denial`` adds ``action_ids``), a document has no producer (adds ``journal_ids``) or the list is ``None``.
A module without the function is checked within the case only. ``ERP_UNAVAILABLE`` and ``TIMEOUT`` of that read are
passed on.

Exception (XAIOS-116): a record of the same actor in state ``approved`` whose ``approval.decision``
is ``auto_by_policy`` passes after rule 3 and the ``expired`` check, and rules 5 to 9 are skipped: it is
the idempotent resubmit of ``submit_action``, which re-validates nothing and only completes what is
missing. Any other ``approved`` record stays ``NOT_SIMULATED``.

Exception (XAIOS-117): the same for a record in state ``pending_approval`` that names its approval item:
the same actor's repeat passes and rules 5 to 9 are skipped; another actor is ``ACTOR_MISMATCH`` (rule 3).
A ``pending_approval`` record without an item stays ``NOT_SIMULATED``.

Rule 9 (XAIOS-109, ``simulation_evidence``, ``NOT_SIMULATED``) closes the gap that ``simulate`` leaves
when its evidence write and its expiry both fail. It is refused when the record's case chain lacks a
``policy_evaluation`` of the same action and action type, or a ``simulation`` with state ``simulated``
and the record's ``payload_hash``, or when two ``simulated`` ``simulation`` records of the action
disagree on ``payload_hash``.

After that refusal the request is expired in place (best effort; a failure changes nothing about
the refusal), so that repeating the same simulation (D39) cannot hand the agent the same dead record
for 60 minutes. A chain that cannot be read is ``INTERNAL_ERROR``: nothing is changed or expired.

Every refusal of rules 1 to 9 appends one ``guard_denial`` (``data``: ``tool``, ``rule``, ``code``,
``actor``, ``run_id``, ``action_id``) to the chain of the record's case, or to ``_platform`` when
there is no such record; the refusal stands even if the record cannot be written.
``TRACKER_UNAVAILABLE``, and ``ERP_UNAVAILABLE`` and ``TIMEOUT`` of the read of ``produced_elsewhere``, are
passed on unchanged; any other failure (a lock timeout of the evidence included) is ``INTERNAL_ERROR`` (a best
effort ``exception`` record is written) and nothing is changed.
"""

from __future__ import annotations

import copy
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn

from aios.common import clock
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import simulate
from aios.gateway.policy import AutonomyStateError
from aios.gateway.prechecks import (
    PLATFORM_CASE,
    Denied,
    _check_step,
    _closed_case_status,
    _echo,
    _is_text,
    _read_item,
)
from aios.gateway.store import UnknownActionRequest

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway

__all__ = ["SIMULATION_MAX_AGE", "TOOL", "check_submission", "expire_request", "is_auto_approved", "is_pending"]

TOOL = "submit_action"
# Fixed by the contract and gateway.md (not a tenant setting); shared with the repeat-simulation rule (XAIOS-93).
SIMULATION_MAX_AGE = timedelta(minutes=60)
_SUMMARY_MAX = 400


class _Refused(Denied):
    """A refusal that adds fields to the ``guard_denial`` data."""

    def __init__(self, rule: str, code: str, message: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(rule, code, message)
        self.extra = dict(extra or {})


def _deny(rule: str, code: str, message: str, extra: Mapping[str, Any] | None = None) -> NoReturn:
    raise _Refused(rule, code, message, extra)


def _step_label(gateway: Gateway, record: Mapping[str, Any]) -> str | None:
    """Best effort: the process step id of the record's step, only for evidence."""
    try:
        item = _read_item(gateway.tracker, record["step_item_id"])
        if item and item.get("case_id") == record["case_id"]:
            step_id = item.get("step_id")
            return step_id if isinstance(step_id, str) else None
    except Exception:  # noqa: BLE001 - evidence detail must not decide anything
        return None
    return None


def expire_request(
    gateway: Gateway, record: Mapping[str, Any], reason: str, from_state: str = "simulated"
) -> dict[str, Any]:
    """Turn a ``simulated`` request (``cancel_action``: also ``pending_approval``) into ``expired``; record it.

    The transition comes first (compare-and-set from ``from_state``), then the evidence with
    ``data`` ``{action_type, payload_hash, state: "expired", reason, run_id}``. Both
    submit (age) and the repeat-simulation rule (XAIOS-93) use it, so the evidence is the same.
    """
    action_id = record["action_id"]
    expired = gateway.store.transition(action_id, from_state, "expired")
    chain.append(
        record["case_id"],
        "simulation",
        {"type": "agent", "id": record["actor"]},
        f"simulated {record['action_type']}: expired ({reason})"[:_SUMMARY_MAX],
        data={
            "action_type": record["action_type"],
            "payload_hash": record["payload_hash"],
            "state": "expired",
            "reason": reason,
            "run_id": record["run_id"],
        },
        step_id=_step_label(gateway, record),
        action_id=action_id,
    )
    return expired


def is_auto_approved(record: Mapping[str, Any]) -> bool:
    """The record was approved by the policy itself (``approval.decision`` is ``auto_by_policy``)."""
    approval = record.get("approval")
    return (
        record.get("state") == "approved"
        and isinstance(approval, Mapping)
        and approval.get("decision") == "auto_by_policy"
    )


def is_pending(record: Mapping[str, Any]) -> bool:
    """The record waits for a person: state ``pending_approval`` with the approval item named (XAIOS-117)."""
    approval = record.get("approval")
    return (
        record.get("state") == "pending_approval"
        and isinstance(approval, Mapping)
        and approval.get("item_id") is not None
    )


def _evidence_problem(record: Mapping[str, Any]) -> str | None:
    """Why the record's case chain does not prove the simulation, or ``None`` when it does.

    Only this action's own records in the record's own case chain count. A damaged blob proves
    nothing and is a problem like missing evidence; a chain that cannot be read is not caught here:
    it is the gateway's fault and becomes ``INTERNAL_ERROR``.
    """
    action_id = record["action_id"]
    records = chain.read(record["case_id"], kinds=["policy_evaluation", "simulation"])
    try:
        found = [(r["kind"], chain.full_data(r)) for r in records if r.get("action_id") == action_id]
    except chain.ChainBroken as exc:
        return f"the simulation evidence cannot be read: {exc.message}"
    if not any(kind == "policy_evaluation" and data.get("action_type") == record["action_type"] for kind, data in found):
        return "no policy_evaluation evidence for this action"
    hashes = {
        data.get("payload_hash")
        for kind, data in found
        if kind == "simulation" and data.get("state") == "simulated"
    }
    if not hashes:
        return "no simulation evidence for this action"
    if hashes != {record["payload_hash"]}:
        return "the simulation evidence does not match the payload_hash of the record"
    return None


def _expire_in_place(gateway: Gateway, record: Mapping[str, Any]) -> None:
    try:
        expire_request(gateway, record, "no simulation evidence at submit")
    except Exception as exc:  # noqa: BLE001 - the refusal stands whatever happens here
        print(
            f"{TOOL}: request {record['action_id']} could not be expired: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )


class _ErpRead(ToolError):
    """The ERP could not be read for the cross-case check of rule 8; passed on to the caller unchanged."""


def _check_producers(gateway: Gateway, actor: str, record: Mapping[str, Any]) -> None:
    """Rule 8 across cases: refuse when the actor produced a document the action takes, or nobody is known to have."""
    produced = getattr(simulate._load_module(record["action_type"]), "produced_elsewhere", None)
    if produced is None:
        return
    try:
        documents = produced(copy.deepcopy(record["payload"]), gateway.erp)
    except ToolError as exc:
        if exc.code in ("ERP_UNAVAILABLE", "TIMEOUT"):
            raise _ErpRead(exc.code, exc.message) from exc
        raise
    if documents is None:
        _deny(
            "separation_of_duties",
            "SEPARATION_OF_DUTIES",
            "the documents of this action cannot be listed completely, so who produced them cannot be checked; "
            "hand this to a person.",
        )
    producers: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for other in gateway.store.list_all():
        document = ((other.get("execution") or {}).get("erp_refs") or {}).get("document_id")
        if document:
            producers.setdefault((other["action_type"], document), []).append(other)
    action_ids = [o["action_id"] for key in documents for o in producers.get(key, []) if o["actor"] == actor]
    journal_ids = [key[1] for key in documents if key not in producers]
    if not action_ids and not journal_ids:
        return
    extra = {name: ids for name, ids in (("action_ids", action_ids), ("journal_ids", journal_ids)) if ids}
    _deny(
        "separation_of_duties",
        "SEPARATION_OF_DUTIES",
        f"who produced {', '.join(journal_ids)} is unknown, so no agent may do this action; hand it to a person."
        if journal_ids
        else "you produced a document this action takes, in an earlier action; another actor must do this one.",
        extra,
    )


def _check(gateway: Gateway, actor: Any, run_id: Any, action_id: Any, rationale: Any) -> dict[str, Any]:
    for name, value in (("actor", actor), ("run_id", run_id), ("action_id", action_id), ("rationale", rationale)):
        if not _is_text(value):
            _deny("input", "SCHEMA_VIOLATION", f"{name} must be a non-blank string; fix it and call again.")
    try:
        record = gateway.store.get(action_id)
    except UnknownActionRequest:
        _deny("exists", "NOT_SIMULATED", "there is no simulation with this action_id; simulate the action first.")
    if record["actor"] != actor:
        _deny("actor", "ACTOR_MISMATCH", "this action was simulated by another actor; submit only your own.")
    case_status = _closed_case_status(gateway.tracker, record["case_id"])  # step 0 (D74), before every other rule
    if case_status is not None:
        _deny(
            "case_status",
            "INVALID_STATUS",
            f"the case is {case_status}; nothing can be submitted on it.",
            {"case_status": case_status},
        )
    if record["state"] == "expired":
        _deny("state", "SIMULATION_EXPIRED", "the simulation has expired; simulate again.")
    if is_auto_approved(record) or is_pending(record):
        return record  # idempotent resubmit (XAIOS-116, XAIOS-117): nothing is checked again
    if record["state"] != "simulated":
        _deny("state", "NOT_SIMULATED", "this action request is not in state simulated; it cannot be submitted.")
    if clock.now() - datetime.fromisoformat(record["created_at"]) > SIMULATION_MAX_AGE:
        expire_request(gateway, record, "older than 60 minutes at submit")
        _deny("age", "SIMULATION_EXPIRED", "the simulation is older than 60 minutes; simulate again.")
    try:
        _check_step(gateway.tracker, actor, record["case_id"], record["step_item_id"])
    except Denied:
        # A concurrent call of the same actor may have parked the step (XAIOS-117) between our read of the
        # record and of the step: then this call is the idempotent resubmit, not a refusal.
        latest = gateway.store.get(action_id)
        if is_pending(latest):
            return latest
        raise
    try:
        level = gateway.effective_level(record["action_type"])
    except AutonomyStateError:
        _deny(
            "autonomy",
            "AUTONOMY_LEVEL",
            "the autonomy state cannot be read, so this action cannot be submitted.",
            {"reason": "state_unreadable"},
        )
    if gateway.autonomy["level_rules"][str(level)]["agent_may_submit"] is not True:
        _deny(
            "autonomy",
            "AUTONOMY_LEVEL",
            f"autonomy level {level} does not allow submitting this action; it can only be simulated.",
            {"level": level},
        )
    _check_producers(gateway, actor, record)  # first: its refusal names what conflicts
    exclusive = gateway.actions[record["action_type"]].get("separation_of_duties") or []
    if exclusive and any(
        other["actor"] == actor for other in gateway.store.list_for_case(record["case_id"], exclusive)
    ):
        _deny(
            "separation_of_duties",
            "SEPARATION_OF_DUTIES",
            "you already acted on a conflicting action type in this case; another actor must do this one.",
        )
    problem = _evidence_problem(record)
    if problem is not None:
        _expire_in_place(gateway, record)
        _deny(
            "simulation_evidence",
            "NOT_SIMULATED",
            "the evidence of this simulation is missing or does not match the request; simulate again.",
            {"reason": problem},
        )
    return record


def _locate(gateway: Gateway, action_id: Any) -> Mapping[str, Any] | None:
    """Best effort: the record, only to know which chain a refusal belongs to."""
    if not _is_text(action_id):
        return None
    try:
        return gateway.store.get(action_id)
    except Exception:  # noqa: BLE001
        return None


def _record_denial(gateway: Gateway, denied: Denied, actor: Any, run_id: Any, action_id: Any) -> None:
    try:
        record = _locate(gateway, action_id)
        data = {
            "tool": TOOL,
            "rule": denied.rule,
            "code": denied.code,
            "actor": _echo(actor),
            "run_id": _echo(run_id),
            "action_id": _echo(action_id),
            **getattr(denied, "extra", {}),
        }
        chain.append(
            record["case_id"] if record else PLATFORM_CASE,
            "guard_denial",
            {"type": "agent", "id": _echo(actor)},
            f"{TOOL} refused by rule {denied.rule}: {denied.code}",
            data=data,
            step_id=_step_label(gateway, record) if record else None,
            action_id=record["action_id"] if record else None,
        )
    except Exception as exc:  # noqa: BLE001 - the refusal must reach the caller whatever happens
        print(
            f"guard_denial evidence not written ({TOOL}, {denied.rule}, {denied.code}): {exc}",
            file=sys.stderr,
            flush=True,
        )


def _log_exception(gateway: Gateway, error: BaseException, actor: Any, run_id: Any, action_id: Any) -> None:
    """Best effort: the failure of the call stands even if this record cannot be written."""
    try:
        record = _locate(gateway, action_id)
        chain.append(
            record["case_id"] if record else PLATFORM_CASE,
            "exception",
            {"type": "agent", "id": _echo(actor)},
            f"{TOOL} failed with INTERNAL_ERROR",
            data={
                "tool": TOOL,
                "code": "INTERNAL_ERROR",
                "actor": _echo(actor),
                "run_id": _echo(run_id),
                "action_id": _echo(action_id),
                "error": f"{type(error).__name__}: {error}"[:_SUMMARY_MAX],
            },
            action_id=record["action_id"] if record else None,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"exception evidence not written ({TOOL}): {exc}", file=sys.stderr, flush=True)


def check_submission(gateway: Gateway, actor: Any, run_id: Any, action_id: Any, rationale: Any) -> dict[str, Any]:
    """Run rules 1 to 9 of one ``submit_action`` call; return the action record that passed."""
    try:
        return _check(gateway, actor, run_id, action_id, rationale)
    except Denied as denied:
        _record_denial(gateway, denied, actor, run_id, action_id)
        raise
    except ToolError as exc:
        if exc.code == "TRACKER_UNAVAILABLE" or isinstance(exc, _ErpRead):
            raise
        error: BaseException = exc
    except Exception as exc:  # noqa: BLE001
        error = exc
    print(f"{TOOL} pre-check failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    _log_exception(gateway, error, actor, run_id, action_id)
    raise ToolError(
        "INTERNAL_ERROR",
        "The gateway could not check this call, so nothing was submitted. Open an exception work item.",
    ) from error
