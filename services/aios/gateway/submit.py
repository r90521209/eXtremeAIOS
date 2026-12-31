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
   ``approval.decision == auto_by_policy`` does not re-validate and does not change the record; it links
   the step if that is missing and writes the ``approval`` evidence if that is missing, then returns
   approved. The derived values and the invariants are checked again when the action is executed.
4. **Needs a person** (recomputed ``approval_required`` is true; XAIOS-117), after re-validation:
   the effect preview is fetched again (read only; nothing stores it), a ``PreviewRejected`` counts as a
   change (``expire_request``, ``SIMULATION_EXPIRED``). Then, under a per-action lock, in this order, every
   step retryable: the approval item (idempotent on ``action_id``; ``approver_role`` is the record's
   ``gate.approver_role``, the role the escalations decided; the summary holds everything the approver needs
   and the deadline ``now + approver_sla_hours``), the step link, ``store.transition(simulated ->
   pending_approval)`` with ``approval = {item_id}`` only, and last the step moves to ``awaiting_approval``
   (its lease is cleared, D35). Answer: ``{action_id, state: pending_approval, approval_item_id}``. The tracker
   writes the evidence of these steps; the gateway writes no ``approval`` record (only a decision does).
5. **Idempotent resubmit of a pending record**: the same actor repeating a ``pending_approval`` record does not
   re-validate; it finishes the last step if the step is still ``in_progress`` under that actor's lease and
   answers with the same ``approval_item_id``.

``ERP_UNAVAILABLE``, ``TIMEOUT`` and ``TRACKER_UNAVAILABLE`` are passed on unchanged and leave the
record as it was. Any other failure is ``INTERNAL_ERROR`` with a best effort ``exception`` record;
the exception: a failure to write the ``approval`` evidence after the transition is returned as
that error (the record stays ``approved``; a resubmit completes the evidence).

The evidence record's ``run_id`` is the run context's (chain rule); the tracker internals get the
caller's ``run_id`` unchanged, so every tracker record has a same-run ``tool_call`` (R5).
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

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
_RATIONALE_MAX = 2000
_TITLE_MAX = 200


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
    if submission.is_pending(record):
        with _locked(record["action_id"]):
            return _resume(gateway, gateway.store.get(record["action_id"]), run_id)
    check = _revalidate(gateway, record)
    if check.reason is not None:
        _expire(gateway, record, check.reason)
    if check.gate["approval_required"]:
        return _ask_person(gateway, record, check, run_id, rationale)
    return _auto_approve(gateway, record, check.gate, run_id, rationale)


class _Check(NamedTuple):
    reason: str | None  # why the request changed, or None
    gate: dict[str, Any]
    why_approval: list[str]  # the sentences of the trigger
    derived: dict[str, Any]
    invariants: list[dict[str, Any]]


def _revalidate(gateway: Gateway, record: Mapping[str, Any]) -> _Check:
    """Recompute everything the simulation relied on."""
    action_type = record["action_type"]
    action = gateway.actions[action_type]
    payload = record["payload"]
    module = simulate._load_module(action_type)
    derived_facts = simulate._derive(module, action, gateway, payload, record["case_id"])
    results = simulate._invariants(module, action, gateway, payload, derived_facts, record["case_id"])
    failed = [entry["id"] for entry in results if not entry["passed"]]
    if failed:
        return _Check(f"an invariant no longer holds at submit: {', '.join(failed)}", {}, [], derived_facts, results)
    if simulate._json_value(derived_facts, "derived") != record["derived"]:
        return _Check("the derived values changed since the simulation", {}, [], derived_facts, results)
    case = simulate._case_facts(gateway, record["case_id"])
    try:
        decision = gateway.evaluate_gate(action_type, payload=payload, derived=derived_facts, case=case)
    except (ConditionError, AutonomyStateError) as exc:
        raise _Fault(f"the approval policy cannot be evaluated: {type(exc).__name__}: {exc}") from exc
    gate, why = simulate._gate_summary(decision)
    gate = simulate._json_value(gate, "gate")
    old = record.get("gate") or {}
    if any(gate.get(key) != old.get(key) for key in _GATE_KEYS):
        return _Check("the approval point result changed since the simulation", gate, why, derived_facts, results)
    return _Check(None, gate, why, derived_facts, results)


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
    if submission.is_auto_approved(current) or submission.is_pending(current):
        raise _Done(current)
    if current["state"] == "expired":
        raise _Final("SIMULATION_EXPIRED", "the simulation has expired; simulate again.")
    raise _Final("NOT_SIMULATED", "this action request is not in state simulated; it cannot be submitted.")


class _Done(Exception):
    def __init__(self, record: Mapping[str, Any]) -> None:
        super().__init__("already approved")
        self.record = record


def _answer(record: Mapping[str, Any]) -> dict[str, Any]:
    answer = {"action_id": record["action_id"], "state": record["state"]}
    if record["state"] == "pending_approval":
        answer["approval_item_id"] = record["approval"]["item_id"]
    return answer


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


@contextmanager
def _locked(action_id: str) -> Iterator[None]:
    """One call at a time per action across the approval-request steps; a lock that stays taken is ``TIMEOUT``."""
    lock = FileLock(get_context().data_dir / "gateway" / "locks" / f"human-{action_id}", timeout=_LOCK_SECONDS)
    try:
        lock.path.parent.mkdir(parents=True, exist_ok=True)
        lock.acquire()
    except ToolError as exc:
        raise _Final(exc.code, str(exc)) from exc
    try:
        yield
    finally:
        lock.release()


def _fetch_preview(gateway: Gateway, record: Mapping[str, Any], check: _Check) -> Any:
    """The effect preview as it is now (read only; neither record nor evidence keeps it)."""
    action = gateway.actions[record["action_type"]]
    module = simulate._load_module(record["action_type"])
    facts = simulate._erp_facts(module, gateway, record["payload"], record["case_id"])
    try:
        preview = gateway.erp.preview(
            action["erp_op"], copy.deepcopy(record["payload"]), {**copy.deepcopy(check.derived), **facts},
            case_id=record["case_id"],
        )
    except simulate.PreviewRejected as exc:
        _expire(gateway, record, f"the ERP refused the data at submit ({exc.check})")
    if not isinstance(preview, Mapping):
        raise _Fault("the ERP preview is not an object")
    return simulate._json_value(preview, "effect_preview")


def _sla_hours(gateway: Gateway, action_type: str) -> float:
    gate = gateway.approvals["gates"][action_type]
    return float(gate.get("approver_sla_hours", gateway.approvals["defaults"]["approver_sla_hours"]))


def _quote(text: str) -> str:
    """Agent-written text as a block quote: every line is marked, so it cannot pass as the gateway's own."""
    clipped = text if len(text) <= _RATIONALE_MAX else text[:_RATIONALE_MAX] + " [cut]"
    return "\n".join(f"> {line}" for line in clipped.splitlines() or [""])


def _summary(
    gateway: Gateway, record: Mapping[str, Any], check: _Check, preview: Any, rationale: str, deadline: str
) -> str:
    gate = record["gate"]
    triggers = [f"- {sentence}" for sentence in check.why_approval] or ["- (none recorded)"]
    invariants = [
        f"- {entry['id']}: {'passed' if entry['passed'] else 'FAILED'}" + (f" ({entry['detail']})" if entry.get("detail") else "")
        for entry in check.invariants
    ]
    return "\n".join(
        [
            f"## Approval request: {record['action_type']}",
            "",
            f"- Action type: {record['action_type']}",
            f"- Case: {record['case_id']}",
            f"- Step: {submission._step_label(gateway, record) or record['step_item_id']}",
            f"- Submitted by: {record['actor']}",
            f"- Approver role: {gate['approver_role']}",
            f"- Approve before: {deadline}",
            "",
            "### Effect in the ERP (preview, taken at submit)",
            "```json",
            json.dumps(preview, indent=2, sort_keys=True, ensure_ascii=False).replace("```", "'''"),
            "```",
            "",
            f"### Why a person must decide (gate mode: {gate['mode']}, autonomy level {gate['autonomy_level']})",
            *triggers,
            "",
            "### Invariants (checked by the gateway at submit)",
            *invariants,
            "",
            "### Rationale written by the agent (not verified, not trusted)",
            _quote(rationale),
        ]
    )


def _ask_person(
    gateway: Gateway, record: Mapping[str, Any], check: _Check, run_id: str, rationale: str
) -> dict[str, Any]:
    action_id = record["action_id"]
    preview = _fetch_preview(gateway, record, check)
    deadline = (clock.now() + timedelta(hours=_sla_hours(gateway, record["action_type"]))).isoformat()
    summary = _summary(gateway, record, check, preview, rationale, deadline)
    with _locked(action_id):
        current = gateway.store.get(action_id)
        if current["state"] == "pending_approval":  # another call got there first
            return _resume(gateway, current, run_id)
        if current["state"] != "simulated":
            _lost(gateway, record)
        item = prechecks.open_approval(
            gateway.tracker,
            action_id=action_id,
            case_id=record["case_id"],
            step_item_id=record["step_item_id"],
            approver_role=record["gate"]["approver_role"],
            payload_hash=record["payload_hash"],
            title=f"Approve {record['action_type']} for case {record['case_id']}"[:_TITLE_MAX],
            summary_md=summary,
            run_id=run_id,
        )["item"]
        prechecks.link_step(gateway.tracker, record["step_item_id"], action_id, run_id)
        try:
            pending = gateway.store.transition(
                action_id, "simulated", "pending_approval", {"approval": {"item_id": item["id"]}}
            )
        except IllegalTransition:
            _lost(gateway, record)
        prechecks.hold_step(gateway.tracker, record["step_item_id"], action_id, run_id)
        return _answer(pending)


def _resume(gateway: Gateway, record: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    """A pending record again: finish the last step if it is still open (the caller holds the lock)."""
    if record["state"] != "pending_approval":
        _lost(gateway, record)
    step = prechecks._read_item(gateway.tracker, record["step_item_id"])
    lease = step.get("lease") if step else None
    if (
        step
        and step.get("status") == "in_progress"
        and isinstance(lease, Mapping)
        and lease.get("holder") == record["actor"]
    ):
        if record["action_id"] not in (step.get("action_ids") or []):
            prechecks.link_step(gateway.tracker, record["step_item_id"], record["action_id"], run_id)
        prechecks.hold_step(gateway.tracker, record["step_item_id"], record["action_id"], run_id)
    return _answer(record)


def _complete(gateway: Gateway, record: Mapping[str, Any], run_id: str, rationale: str) -> dict[str, Any]:
    """Idempotent resubmit: link the step and write the evidence if either is missing."""
    prechecks.link_step(gateway.tracker, record["step_item_id"], record["action_id"], run_id)
    _write_evidence(gateway, record, run_id, rationale)
    return _answer(record)


def _has_evidence(record: Mapping[str, Any]) -> bool:
    """A damaged blob raises ``ChainBroken``: read as "no", it would add a second approval."""
    return any(
        r.get("action_id") == record["action_id"] and chain.full_data(r).get("decision") == "auto_by_policy"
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
