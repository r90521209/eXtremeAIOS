"""``submit_action`` after the pre-checks: re-validation, expiry and the auto-approval path (XAIOS-116). CONTROL CHAIN.

:func:`submit` runs ``Gateway.precheck_submission`` first (rules 0 to 9; its refusals pass
unchanged), then:

1. **Re-validation** (record in state ``simulated``): the same ``_derive`` and ``_invariants`` of
   :mod:`aios.gateway.simulate` are run again on the same action module, the ERP and business
   rules as they are now, and the approval point is evaluated again with the case facts read from
   the tracker now. The request is *changed* when any invariant fails, when the recomputed derived
   values (JSON, ``Decimal`` as string) differ from the record's, or when the recomputed gate
   summary (``mode``, ``approval_required``, ``approver_role``, ``matched_clauses``,
   ``autonomy_level``) differs from the record's. A changed request is expired with
   ``expire_request`` (the reason says which kind) and the call returns ``SIMULATION_EXPIRED``.
   ``preview`` is not run again. A policy that cannot be evaluated (``ConditionError``,
   ``AutonomyStateError``) neither approves nor expires: ``INTERNAL_ERROR``, record unchanged.
2. **Auto approval** (recomputed ``approval_required`` is false), every window retryable:
   the step link (idempotent, the calling agent's ``run_id``), then
   ``store.transition(simulated -> approved)`` with ``approval = {decision: auto_by_policy,
   decided_by: "policy:<policy_version>", decided_at: now, item_id: null}``, then one ``approval``
   evidence record. State first, evidence second (D34). Two concurrent calls: the compare-and-set
   of the store lets one transition win; the other returns the current state and writes no
   evidence.
3. **Idempotent resubmit**: the same actor submitting a record that is ``approved`` with
   ``approval.decision == auto_by_policy`` re-validates and changes nothing; it links the step if
   that is missing and writes the ``approval`` evidence if that is missing, then returns approved.
4. **Needs a person** (recomputed ``approval_required`` is true): ``INTERNAL_ERROR``, nothing is
   changed or written. T06-4d replaces this branch; until then it fails closed.

``ERP_UNAVAILABLE``, ``TIMEOUT`` and ``TRACKER_UNAVAILABLE`` are passed on unchanged and leave the
record as it was. Any other failure is ``INTERNAL_ERROR`` with a best effort ``exception`` record;
the exception: a failure to write the ``approval`` evidence after the transition is returned as
that error (the record stays ``approved``; a resubmit completes the evidence).

The evidence record's ``run_id`` is the run context's (chain rule); the tracker internals get the
caller's ``run_id`` unchanged, so every tracker record has a same-run ``tool_call`` (R5).
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from aios.common import clock
from aios.common.conditions import ConditionError
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.evidence import chain
from aios.gateway import prechecks, simulate, submission
from aios.gateway.policy import AutonomyStateError
from aios.gateway.store import IllegalTransition

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway

__all__ = ["submit"]

TOOL = submission.TOOL
_PASS_THROUGH = frozenset({"ERP_UNAVAILABLE", "TIMEOUT", "TRACKER_UNAVAILABLE"})
_GATE_KEYS = ("mode", "approval_required", "approver_role", "matched_clauses", "autonomy_level")
_GATEWAY = {"type": "service", "id": "gateway"}
_DECIDED_BY_PREFIX = "policy:"
_LOCK_SECONDS = 10


class _Final(ToolError):
    """An answer the call decided on purpose; the wrapper returns it as it is."""


def submit(gateway: Gateway, actor: str, run_id: str, action_id: str, rationale: str) -> dict[str, Any]:
    """Submit one simulated action; ``precheck_submission`` runs first and its refusals pass unchanged."""
    record = gateway.precheck_submission(actor, run_id, action_id, rationale)
    try:
        return _submit(gateway, record, run_id, rationale)
    except _Final:
        raise
    except _Done as done:  # another call approved it first: the current state, no second evidence
        return _answer(done.record)
    except ToolError as exc:
        if exc.code in _PASS_THROUGH:
            raise
        error: BaseException = exc
    except Exception as exc:  # noqa: BLE001
        error = exc
    print(f"{TOOL} failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    submission._log_exception(gateway, error, actor, run_id, action_id)
    raise ToolError(
        "INTERNAL_ERROR",
        "The gateway could not submit this action, so nothing was changed that a repeat cannot complete. "
        "Open an exception work item.",
    ) from error


def _submit(gateway: Gateway, record: dict[str, Any], run_id: str, rationale: str) -> dict[str, Any]:
    if submission.is_auto_approved(record):
        return _complete(gateway, record, run_id, rationale)
    reason, gate = _revalidate(gateway, record)
    if reason is not None:
        _expire(gateway, record, reason)
    if gate["approval_required"]:
        # T06-4d turns this into the approval request; until then a person's decision cannot be asked for.
        raise _Final("INTERNAL_ERROR", "This action needs a person's approval, which the gateway cannot ask for yet.")
    return _auto_approve(gateway, record, gate, run_id, rationale)


def _revalidate(gateway: Gateway, record: Mapping[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Recompute everything the simulation relied on; return ``(why it changed or None, new gate)``."""
    action_type = record["action_type"]
    action = gateway.actions[action_type]
    payload = record["payload"]
    module = simulate._load_module(action_type)
    derived_facts = simulate._derive(module, action, gateway, payload)
    results = simulate._invariants(module, action, gateway, payload, derived_facts)
    failed = [entry["id"] for entry in results if not entry["passed"]]
    if failed:
        return f"an invariant no longer holds at submit: {', '.join(failed)}", {}
    if simulate._json_value(derived_facts, "derived") != record["derived"]:
        return "the derived values changed since the simulation", {}
    case = simulate._case_facts(gateway, record["case_id"])
    try:
        decision = gateway.evaluate_gate(action_type, payload=payload, derived=derived_facts, case=case)
    except (ConditionError, AutonomyStateError) as exc:
        raise _Fault(f"the approval policy cannot be evaluated: {type(exc).__name__}: {exc}") from exc
    gate, _ = simulate._gate_summary(decision)
    gate = simulate._json_value(gate, "gate")
    old = record.get("gate") or {}
    if any(gate.get(key) != old.get(key) for key in _GATE_KEYS):
        return "the approval point result changed since the simulation", gate
    return None, gate


class _Fault(Exception):
    """A fault of the gateway's own parts; becomes INTERNAL_ERROR with the record unchanged."""


def _expire(gateway: Gateway, record: Mapping[str, Any], reason: str) -> None:
    try:
        submission.expire_request(gateway, record, reason)
    except IllegalTransition:
        _lost(gateway, record)
    raise _Final("SIMULATION_EXPIRED", f"{reason}; the simulation is no longer valid, simulate again.")


def _lost(gateway: Gateway, record: Mapping[str, Any]) -> None:
    """Another call moved the record first; answer from what it is now (no second evidence)."""
    current = gateway.store.get(record["action_id"])
    if submission.is_auto_approved(current):
        raise _Done(current)
    if current["state"] == "expired":
        raise _Final("SIMULATION_EXPIRED", "the simulation has expired; simulate again.")
    raise _Final("NOT_SIMULATED", "this action request is not in state simulated; it cannot be submitted.")


class _Done(Exception):
    def __init__(self, record: Mapping[str, Any]) -> None:
        super().__init__("already approved")
        self.record = record


def _answer(record: Mapping[str, Any]) -> dict[str, Any]:
    return {"action_id": record["action_id"], "state": record["state"]}


def _auto_approve(
    gateway: Gateway, record: Mapping[str, Any], gate: Mapping[str, Any], run_id: str, rationale: str
) -> dict[str, Any]:
    action_id = record["action_id"]
    prechecks.link_step(gateway.tracker, record["step_item_id"], action_id, run_id)
    version = gateway.approvals["policy_version"]
    approval = {
        "decision": "auto_by_policy",
        "decided_by": f"{_DECIDED_BY_PREFIX}{version}",
        "decided_at": clock.now().isoformat(),
        "item_id": None,
    }
    try:
        approved = gateway.store.transition(action_id, "simulated", "approved", {"approval": approval})
    except IllegalTransition:
        _lost(gateway, record)
    _write_evidence(gateway, approved, run_id, rationale)
    return _answer(approved)


def _complete(gateway: Gateway, record: Mapping[str, Any], run_id: str, rationale: str) -> dict[str, Any]:
    """Idempotent resubmit: link the step and write the evidence if either is missing."""
    prechecks.link_step(gateway.tracker, record["step_item_id"], record["action_id"], run_id)
    _write_evidence(gateway, record, run_id, rationale)
    return _answer(record)


def _has_evidence(record: Mapping[str, Any]) -> bool:
    return any(
        r.get("action_id") == record["action_id"]
        and isinstance(r.get("data"), Mapping)
        and r["data"].get("decision") == "auto_by_policy"
        for r in chain.read(record["case_id"], kinds=["approval"])
    )


def _write_evidence(gateway: Gateway, record: Mapping[str, Any], run_id: str, rationale: str) -> None:
    """Write the ``approval`` record unless the action has one; a failure is the answer of the call.

    "Is there one" and "append it" are one step: a lock file per action in the gateway's state
    directory is held across both (``FileLock``, so it also excludes other gateway processes).
    The winner of a transition and any number of resubmits therefore leave exactly one record.
    A lock that cannot be taken in time is ``TIMEOUT`` (retryable); the record stays approved.
    """
    lock = get_context().data_dir / "gateway" / "locks" / f"approval-{record['action_id']}"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(lock, timeout=_LOCK_SECONDS):
            if not _has_evidence(record):
                _append_evidence(gateway, record, run_id, rationale)
    except ToolError as exc:
        raise _Final(exc.code, str(exc)) from exc


def _append_evidence(gateway: Gateway, record: Mapping[str, Any], run_id: str, rationale: str) -> None:
    decided_by = record["approval"]["decided_by"]
    gate = record["gate"]
    chain.append(
        record["case_id"],
        "approval",
        _GATEWAY,
        f"approved {record['action_type']}: auto_by_policy"[:400],
        data={
            "decision": "auto_by_policy",
            "gate_mode": gate["mode"],
            "policy_version": decided_by.removeprefix(_DECIDED_BY_PREFIX),
            "autonomy_level": gate["autonomy_level"],
            "action_type": record["action_type"],
            "run_id": run_id,
            "rationale": rationale,
        },
        step_id=submission._step_label(gateway, record),
        action_id=record["action_id"],
    )
