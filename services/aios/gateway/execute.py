"""``execute_action``: approval check, ERP write and read-back verification (XAIOS-62, gateway.md section 4). CONTROL CHAIN.

Pre-checks, in this order: the gateway is not suspended (``SUSPENDED``); the inputs are non-blank
strings (``SCHEMA_VIOLATION``); the record exists (else ``NOT_APPROVED``); the caller is the actor
who simulated it (``ACTOR_MISMATCH``). Each refusal appends one ``guard_denial`` to the case chain.

Then, by the state of the record (D74: for ``pending_approval`` and ``approved`` the case is read first; a
``cancelled`` or ``closed`` case is ``INVALID_STATUS`` with a ``guard_denial`` of rule ``case_status`` and
``case_status`` in its data, and nothing else changes; ``executing``, ``executed`` and final states skip it):

- ``pending_approval``: the approval item is read from the tracker. Undecided: answer
  ``pending_approval``, nothing changes. Rejected: ``denied`` and an ``approval`` record with decision
  ``rejected``. Approved: the decider must be a human who holds the item's ``approver_role`` (and the
  role the record's gate chose), must not be the submitting identity, the item's ``payload_hash`` and
  ``action_id`` must be the record's, and ``decided_by``, ``decided_at`` and the decision must be there
  and consistent. Pass: ``approved`` and an ``approval`` record; fail: ``NOT_APPROVED`` and a
  ``guard_denial``. The call then goes on as ``approved``.
- ``approved`` (the stored approval is checked again, the status alone is not trusted; an approval
  ``auto_by_policy`` is void if the approval gate, evaluated with the level that applies now, asks for a
  person: the request expires, no ERP call, ``guard_denial`` rule ``autonomy``, D62): the derived
  values and the invariants are computed again; a change expires the request (``EXPIRED``). Then the
  compare-and-set ``approved -> executing`` (this is how an approval is consumed once), the ERP write
  with ``action_id`` as idempotency key, ``executed`` and an ``execution`` record with the document
  number, the module's ``verify`` read-back, and ``verified`` or ``failed`` with a ``verification``
  record.
- ``executing`` (an earlier execution was interrupted; the stored approval is checked again): the
  ERP is asked, read-only, whether a write of the stored ``erp_op`` is recorded under the key
  (``action_id``).
  Recorded: nothing is derived or checked again (that write may have changed the ERP); it is sent with
  the stored ``derived`` and payload and the same key, so the ERP replays its result.
  Not recorded: the interruption came before the write, so the derived values and invariants are
  computed again as for ``approved``. A block set in the meantime must stop the write (D52: some
  checks, such as a payment block, exist only in the invariants). Unchanged and passing: the write.
  Otherwise no write: ``executing -> failed`` with the reason in the ``execution`` record.
  A retryable error (``ERP_UNAVAILABLE``, ``TIMEOUT``, ``TRACKER_UNAVAILABLE``) of the question or
  the checks, or ``ERP_UNAVAILABLE`` or ``TIMEOUT`` of a resumed write, is passed on and the record
  stays ``executing``. Another fault of the question or the checks writes nothing and leaves it
  ``executing`` too (``INTERNAL_ERROR``); another error of the write ends in ``failed``.
- ``verified``, ``failed``, ``compensated``: the stored result, no ERP call, no evidence.
  ``denied``: state ``denied``. ``expired``: ``EXPIRED``. Any other state (``simulated``, ``rejected``):
  ``NOT_APPROVED``.
- ``executed`` (written, not yet read back): the stored approval is checked, then only the read-back
  and what follows it run, with the stored ``execution.erp_refs`` and ``derived`` (D56): no ERP write,
  no new derivation, no invariants. ``ERP_UNAVAILABLE`` or ``TIMEOUT`` of the read-back is passed on and
  the record stays ``executed``.

A failed read-back (``executed -> failed``) of an action whose catalog entry declares a
``compensation`` calls that ``erp_op`` once, with the references of the original write and the key
``<action_id>:compensation``. Success: ``compensated`` and a ``compensation`` record. Any error, also
an adapter without that operation: the record stays ``failed`` with an ``exception`` record and it is
never tried again. A failed ERP write (``executing -> failed``) is not compensated.

``verification`` records its UTC time ``at``. A call that brought a request to ``verified``,
``failed`` or ``compensated`` (also one that then failed on evidence) checks the evidence chains
(XAIOS-250, :mod:`aios.gateway.chain_check`) and evaluates the autonomy downgrade (XAIOS-229,
:mod:`aios.gateway.downgrade`) after the action lock is released; a failure there is reported on
stderr and does not change the answer.

Known limits, none of them retried: a crash or an evidence write error after ``failed`` is stored and
before the compensation runs leaves the write uncompensated (a killed process writes no ``exception``
record) and later calls return the stored ``failed``. A compensation done in the ERP but interrupted
before ``compensated`` is stored leaves ``failed`` without a ``compensation`` record: a person must
check the ERP before reversing by hand. ``execution.attempts`` does not count the resumes that stay
``executing`` (the store has no ``executing -> executing``).

``ERP_UNAVAILABLE``, ``TIMEOUT`` and ``TRACKER_UNAVAILABLE`` before ``executing`` are passed on and
leave the record as it was. An ERP failure of the first write after ``executing`` makes the record
``failed``. Any other failure is ``INTERNAL_ERROR`` with a best effort ``exception`` record.

Every state change is written first and its evidence second (D34). The engine knows no action: it is
driven by the catalog's ``erp_op`` and ``compensation`` and the action module's ``verify``.
"""

from __future__ import annotations

import copy
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn

from aios.common import clock
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.evidence import chain
from aios.gateway import chain_check, downgrade, prechecks, simulate, submission
from aios.gateway.store import IllegalTransition, UnknownActionRequest

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway

__all__ = ["TOOL", "execute"]

TOOL = "execute_action"
_PASS_THROUGH = frozenset({"ERP_UNAVAILABLE", "TIMEOUT", "TRACKER_UNAVAILABLE"})
_RESUME_AGAIN = frozenset({"ERP_UNAVAILABLE", "TIMEOUT"})  # a resumed write stays ``executing`` on these
_GATEWAY = {"type": "service", "id": "gateway"}
_LOCK_SECONDS = 10
_SUMMARY_MAX = 400
_STORED_RESULT = frozenset({"verified", "failed", "compensated"})


class _Final(ToolError):
    """An answer the call decided on purpose; the wrapper returns it as it is."""


def execute(gateway: Gateway, actor: str, run_id: str, action_id: str) -> dict[str, Any]:
    """Execute one approved action (or advance a pending one) and verify it."""
    gateway.check_not_suspended(TOOL)
    before = None
    try:
        _precheck(gateway, actor, run_id, action_id)
        with _locked(action_id):
            record = gateway.store.get(action_id)
            before = record["state"]
            return _execute(gateway, record, run_id)
    except _Final:
        raise
    except ToolError as exc:
        if exc.code in _PASS_THROUGH:
            raise
        error: BaseException = exc
    except Exception as exc:  # noqa: BLE001
        error = exc
    finally:
        if before is not None and before not in _STORED_RESULT:
            _after_final(gateway, action_id)
    print(f"{TOOL} failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    submission._log_exception(gateway, error, actor, run_id, action_id)
    raise ToolError(
        "INTERNAL_ERROR",
        "The gateway could not execute this action; check its state before you call again. "
        "Open an exception work item.",
    ) from error


def _after_final(gateway: Gateway, action_id: str) -> None:
    """After a call that finished an action; never changes or hides the answer of that call.

    The chain check comes first, before the downgrade can write evidence to a case; a failure of
    one does not stop the other. A state that cannot be read is checked like a final one.
    """
    try:
        if gateway.store.get(action_id)["state"] not in _STORED_RESULT:
            return
    except Exception as exc:  # noqa: BLE001
        print(f"state of {action_id} not read: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    for name, evaluate in (("evidence chain check", chain_check.check), ("autonomy downgrade", downgrade.evaluate)):
        try:
            evaluate(gateway)
        except Exception as exc:  # noqa: BLE001 - the next evaluation starts from the records again
            print(f"{name} not completed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _refuse(
    gateway: Gateway, record: Mapping[str, Any] | None, rule: str, code: str, message: str, run_id: Any, actor: Any,
    extra: Mapping[str, Any] | None = None,
) -> NoReturn:
    """One ``guard_denial`` on the case chain (best effort), then the refusal."""
    try:
        chain.append(
            record["case_id"] if record else prechecks.PLATFORM_CASE,
            "guard_denial",
            {"type": "agent", "id": prechecks._echo(actor)},
            f"{TOOL} refused by rule {rule}: {code}",
            data={
                "tool": TOOL,
                "rule": rule,
                "code": code,
                "actor": prechecks._echo(actor),
                "run_id": prechecks._echo(run_id),
                "action_id": record["action_id"] if record else None,
                **(extra or {}),
            },
            step_id=submission._step_label(gateway, record) if record else None,
            action_id=record["action_id"] if record else None,
        )
    except Exception as exc:  # noqa: BLE001 - the refusal must reach the caller whatever happens
        print(f"guard_denial evidence not written ({TOOL}, {rule}, {code}): {exc}", file=sys.stderr, flush=True)
    raise _Final(code, message)


def _precheck(gateway: Gateway, actor: Any, run_id: Any, action_id: Any) -> dict[str, Any]:
    for name, value in (("actor", actor), ("run_id", run_id), ("action_id", action_id)):
        if not _text(value):
            _refuse(gateway, None, "input", "SCHEMA_VIOLATION", f"{name} must be a non-blank string.", run_id, actor)
    try:
        record = gateway.store.get(action_id)
    except UnknownActionRequest:
        _refuse(gateway, None, "exists", "NOT_APPROVED", "there is no action request with this action_id.", run_id, actor)
    if record["actor"] != actor:
        _refuse(
            gateway, record, "actor", "ACTOR_MISMATCH", "this action was simulated by another actor; execute only your own.",
            run_id, actor,
        )
    return record


@contextmanager
def _locked(action_id: str) -> Iterator[None]:
    """One execute call at a time per action; a lock that stays taken is ``TIMEOUT``."""
    lock = FileLock(get_context().data_dir / "gateway" / "locks" / f"execute-{action_id}", timeout=_LOCK_SECONDS)
    try:
        lock.path.parent.mkdir(parents=True, exist_ok=True)
        lock.acquire()
    except ToolError as exc:
        raise _Final(exc.code, str(exc)) from exc
    try:
        yield
    finally:
        lock.release()


def _result(record: Mapping[str, Any]) -> dict[str, Any]:
    execution = record.get("execution") or {}
    return {
        "action_id": record["action_id"],
        "state": record["state"],
        "erp_refs": dict(execution.get("erp_refs") or {}),
        "verification": dict(record.get("verification") or {}),
    }


def _execute(gateway: Gateway, record: dict[str, Any], run_id: str) -> dict[str, Any]:
    state = record["state"]
    actor = record["actor"]
    if state in _STORED_RESULT or state == "denied":
        return _result(record)
    if state == "expired":
        _refuse(gateway, record, "state", "EXPIRED", "the request has expired; simulate again.", run_id, actor)
    if state == "executing":
        return _resume(gateway, record, run_id)
    if state == "executed":
        # written, not yet read back: no ERP write, no new derivation; only the read-back (steps 5 to 7)
        _check_stored_approval(gateway, record, run_id)
        module = simulate._load_module(record["action_type"])
        return _verify(gateway, record, module, record["derived"], run_id)
    if state == "pending_approval":
        _check_case_status(gateway, record, run_id)
        record = _decide(gateway, record, run_id)
        if record["state"] != "approved":
            return _result(record)
    elif state != "approved":
        _refuse(gateway, record, "state", "NOT_APPROVED", f"the request is in state {state}, not approved.", run_id, actor)
    else:
        _check_case_status(gateway, record, run_id)
    return _run(gateway, record, run_id)


def _check_case_status(gateway: Gateway, record: Mapping[str, Any], run_id: str) -> None:
    """D74: no decision and no ERP write on a ``cancelled`` or ``closed`` case; a failed read is raised, not allowed."""
    case_status = prechecks._closed_case_status(gateway.tracker, record["case_id"])
    if case_status is not None:
        _refuse(
            gateway, record, "case_status", "INVALID_STATUS",
            f"the case is {case_status}; nothing can be executed on it.", run_id, record["actor"],
            {"case_status": case_status},
        )


# --- pending_approval: read the decision of the person --------------------------------------------
def _decide(gateway: Gateway, record: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Look the approval item up; return the record as it is after the decision (or still pending)."""
    actor = record["actor"]
    approval = record.get("approval") or {}
    item_id = approval.get("item_id")
    item = prechecks._read_item(gateway.tracker, item_id) if _text(item_id) else None
    if item is None or item.get("type") != "approval":
        _refuse(gateway, record, "approval_item", "NOT_APPROVED", "the approval item cannot be found.", run_id, actor)
    status = item.get("status")
    if status == "pending":
        return record
    if status not in ("approved", "rejected"):
        _refuse(gateway, record, "approval_item", "NOT_APPROVED", "the approval item has no valid decision.", run_id, actor)
    decided_by, decided_at = item.get("decided_by"), item.get("decided_at")
    if not _text(decided_by) or not _aware(decided_at):
        _refuse(gateway, record, "decision", "NOT_APPROVED", "the decision lacks decided_by or decided_at.", run_id, actor)
    decision = {"item_id": item_id, "decision": status, "decided_by": decided_by, "decided_at": decided_at}
    if status == "rejected":
        denied, won = _move(gateway, record, "pending_approval", "denied", {"approval": decision})
        if won:
            _approval_evidence(gateway, denied, item, run_id)
        return denied
    role = item.get("approver_role")
    problem = None
    if item.get("action_id") != record["action_id"]:
        problem = "the approval item belongs to another action"
    elif item.get("payload_hash") != record["payload_hash"]:
        problem = "the approval was given for other content than this request"
    elif role != (record.get("gate") or {}).get("approver_role"):
        problem = "the approval item names another approver role than the request"
    elif decided_by == actor:
        problem = "the decider is the submitting identity"
    elif not gateway.tracker.decider_holds_role(decided_by, role):
        problem = "the decider does not hold the approver role"
    if problem is not None:
        _refuse(gateway, record, "approval", "NOT_APPROVED", f"{problem}; the action is not approved.", run_id, actor)
    approved, won = _move(gateway, record, "pending_approval", "approved", {"approval": decision})
    if won:
        _approval_evidence(gateway, approved, item, run_id)
    return approved


def _aware(value: Any) -> bool:
    try:
        return isinstance(value, str) and "T" in value and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _move(
    gateway: Gateway, record: Mapping[str, Any], from_state: str, to_state: str, changes: Mapping[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Compare-and-set; ``(record, True)`` for the winner, ``(current record, False)`` if another call got there."""
    try:
        return gateway.store.transition(record["action_id"], from_state, to_state, changes), True
    except IllegalTransition:
        current = gateway.store.get(record["action_id"])
        if current["state"] == to_state:
            return current, False
        raise


def _approval_evidence(gateway: Gateway, record: Mapping[str, Any], item: Mapping[str, Any], run_id: str) -> None:
    approval = record["approval"]
    chain.append(
        record["case_id"],
        "approval",
        _GATEWAY,
        f"{approval['decision']} {record['action_type']}: decided by {approval['decided_by']}"[:_SUMMARY_MAX],
        data={
            "decision": approval["decision"],
            "decided_by": approval["decided_by"],
            "decider_role": item.get("approver_role"),
            "decided_at": approval["decided_at"],
            "item_id": approval["item_id"],
            "action_type": record["action_type"],
            "payload_hash": record["payload_hash"],
            "run_id": run_id,
        },
        step_id=submission._step_label(gateway, record),
        action_id=record["action_id"],
    )


# --- approved: invariants, write, read-back ---------------------------------------------------------
def _check_stored_approval(gateway: Gateway, record: Mapping[str, Any], run_id: str) -> None:
    approval = record.get("approval")
    approval = approval if isinstance(approval, Mapping) else {}
    decided_by, decision = approval.get("decided_by"), approval.get("decision")
    if decision == "auto_by_policy":
        ok = approval.get("item_id") is None and str(decided_by).startswith("policy:")
    else:
        ok = decision == "approved" and _text(approval.get("item_id")) and decided_by != record["actor"]
    if not ok or not _text(decided_by) or not _aware(approval.get("decided_at")):
        _refuse(
            gateway, record, "approval", "NOT_APPROVED", "the stored approval is incomplete or inconsistent.",
            run_id, record["actor"],
        )


def _recheck(gateway: Gateway, record: Mapping[str, Any]) -> tuple[Any, dict[str, Any], str | None]:
    """Derive and check again before a first write: the module, the derived values and why not to write (or None)."""
    action = gateway.actions[record["action_type"]]
    payload = record["payload"]
    module = simulate._load_module(record["action_type"])
    derived = simulate._derive(module, action, gateway, payload, record["case_id"])
    results = simulate._invariants(module, action, gateway, payload, derived, record["case_id"])
    failed = [entry["id"] for entry in results if not entry["passed"]]
    reason = None
    if failed:
        reason = f"an invariant no longer holds at execution: {', '.join(failed)}"
    elif simulate._json_value(derived, "derived") != record["derived"]:
        reason = "the derived values changed since the simulation"
    return module, derived, reason


def _run(gateway: Gateway, record: dict[str, Any], run_id: str) -> dict[str, Any]:
    action_id = record["action_id"]
    _check_stored_approval(gateway, record, run_id)
    _recheck_autonomy(gateway, record, run_id)
    action = gateway.actions[record["action_type"]]
    module, derived, reason = _recheck(gateway, record)
    if reason is not None:
        _expire(gateway, record, reason, run_id)
    try:
        executing = gateway.store.transition(
            action_id,
            "approved",
            "executing",
            {"execution": {"erp_op": action["erp_op"], "idempotency_key": action_id, "attempts": 1}},
        )
    except IllegalTransition:  # another call consumed the approval first
        current = gateway.store.get(action_id)
        if current["state"] in _STORED_RESULT:
            return _result(current)
        _refuse(
            gateway, current, "state", "NOT_APPROVED", "the approval has been used already.", run_id, record["actor"]
        )
    return _write(gateway, executing, module, derived, run_id)


def _recheck_autonomy(gateway: Gateway, record: Mapping[str, Any], run_id: str) -> None:
    """D62: an approval given by policy is void if the level that applies now asks for a person.

    Human approvals are not looked at again. A gate that cannot be evaluated (for example an unreadable
    ``autonomy_state.json``) raises, so nothing is written (the call ends as ``INTERNAL_ERROR``).
    """
    if (record.get("approval") or {}).get("decision") != "auto_by_policy":
        return
    action_type, payload = record["action_type"], record["payload"]
    module = simulate._load_module(action_type)
    derived = simulate._derive(module, gateway.actions[action_type], gateway, payload, record["case_id"])
    case = simulate._case_facts(gateway, record["case_id"])
    decision = gateway.evaluate_gate(action_type, payload=payload, derived=derived, case=case)
    if not decision.approval_required:
        return
    try:
        gateway.store.transition(record["action_id"], "approved", "expired")
    except IllegalTransition:
        pass  # another call moved it; the answer is the same
    _refuse(
        gateway, record, "autonomy", "EXPIRED",
        "the autonomy level was lowered since the approval; the request has expired, simulate again.",
        run_id, record["actor"],
    )


def _expire(gateway: Gateway, record: Mapping[str, Any], reason: str, run_id: str) -> NoReturn:
    try:
        gateway.store.transition(record["action_id"], "approved", "expired")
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
                "run_id": run_id,
            },
            step_id=submission._step_label(gateway, record),
            action_id=record["action_id"],
        )
    except IllegalTransition:
        pass  # another call moved it; the answer is the same
    raise _Final("EXPIRED", f"{reason}; the approval is void, simulate again.")


def _resume(gateway: Gateway, record: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Go on with an interrupted execution; the ERP says whether its write already happened.

    Nothing is written unless the answer is a plain yes (replay) or a plain no and the checks pass again (D52).
    """
    _check_stored_approval(gateway, record, run_id)
    action_id = record["action_id"]
    written = gateway.erp.recorded_write(record["execution"]["erp_op"], idempotency_key=action_id)
    if written is True:
        module = simulate._load_module(record["action_type"])
        return _write(gateway, record, module, record["derived"], run_id, resumed=True, replay=True)
    if written is not False:
        raise TypeError("recorded_write did not return a boolean")
    module, derived, reason = _recheck(gateway, record)
    if reason is None:
        return _write(gateway, record, module, derived, run_id, resumed=True)
    failed = gateway.store.transition(action_id, "executing", "failed", {"execution": record["execution"]})
    _execution_evidence(
        gateway, failed, run_id, "failed", {"error": f"not written on resume: {reason}"[:_SUMMARY_MAX]}
    )
    return _result(failed)


def _write(
    gateway: Gateway, executing: dict[str, Any], module: Any, derived: Mapping[str, Any], run_id: str,
    *, resumed: bool = False, replay: bool = False,
) -> dict[str, Any]:
    action_id = executing["action_id"]
    execution = executing["execution"]
    if resumed:  # the store has no executing -> executing: the count is written with the next state
        execution = {**execution, "attempts": execution.get("attempts", 1) + 1}
    try:
        facts = copy.deepcopy(dict(derived))
        # An action that must record its approver (XAIOS-185) takes it from the stored action record only.
        approval_facts = getattr(module, "approval_facts", None)
        if approval_facts is not None:
            facts.update(approval_facts(copy.deepcopy(executing)))
        if not replay:  # a recorded write answers without looking at them (XAIOS-253)
            facts.update(simulate._erp_facts(module, gateway, executing["payload"], executing["case_id"]))
        refs = gateway.erp.execute(
            execution["erp_op"],
            copy.deepcopy(executing["payload"]),
            facts,
            case_id=executing["case_id"],
            idempotency_key=action_id,
        )
        refs = simulate._json_value(refs, "erp_refs")
        if not isinstance(refs, dict):
            raise TypeError("the ERP write did not return an object")
    except Exception as exc:  # after "executing" a failure of the write ends in failed
        if resumed and isinstance(exc, ToolError) and exc.code in _RESUME_AGAIN:
            raise
        code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
        failed = gateway.store.transition(action_id, "executing", "failed", {"execution": execution})
        _execution_evidence(gateway, failed, run_id, "failed", {"error": f"{code}: {exc}"[:_SUMMARY_MAX]})
        return _result(failed)
    executed = gateway.store.transition(
        action_id, "executing", "executed", {"execution": {**execution, "erp_refs": refs}}
    )
    _execution_evidence(gateway, executed, run_id, "executed", {"erp_refs": refs, "document_number": refs.get("document_id")})
    return _verify(gateway, executed, module, derived, run_id)


def _execution_evidence(
    gateway: Gateway, record: Mapping[str, Any], run_id: str, state: str, extra: Mapping[str, Any]
) -> None:
    chain.append(
        record["case_id"],
        "execution",
        _GATEWAY,
        f"executed {record['action_type']}: {state}"[:_SUMMARY_MAX],
        data={
            "action_type": record["action_type"],
            "erp_op": record["execution"]["erp_op"],
            "idempotency_key": record["action_id"],
            "state": state,
            "run_id": run_id,
            **extra,
        },
        step_id=submission._step_label(gateway, record),
        action_id=record["action_id"],
    )


def _verify(
    gateway: Gateway, executed: dict[str, Any], module: Any, derived: Mapping[str, Any], run_id: str
) -> dict[str, Any]:
    outcome = module.verify(
        copy.deepcopy(executed["payload"]), copy.deepcopy(derived), copy.deepcopy(executed["execution"]["erp_refs"]), gateway.erp
    )
    if isinstance(outcome, Mapping):
        passed, detail = outcome.get("passed"), outcome.get("detail", "")
    else:
        passed, detail = getattr(outcome, "passed", None), getattr(outcome, "detail", "")
    if not isinstance(passed, bool):
        raise TypeError("verify did not return a result with a boolean passed")
    verification = {"passed": passed, "detail": str(detail or "")[:_SUMMARY_MAX], "at": clock.now().isoformat()}
    final = gateway.store.transition(
        executed["action_id"], "executed", "verified" if passed else "failed", {"verification": verification}
    )
    chain.append(
        final["case_id"],
        "verification",
        _GATEWAY,
        f"verified {final['action_type']}: {'passed' if passed else 'FAILED'}"[:_SUMMARY_MAX],
        data={
            "action_type": final["action_type"],
            "passed": passed,
            "detail": verification["detail"],
            "erp_refs": final["execution"]["erp_refs"],
            "run_id": run_id,
        },
        step_id=submission._step_label(gateway, final),
        action_id=final["action_id"],
    )
    if not passed:
        final = _compensate(gateway, final, run_id)
    return _result(final)


def _compensate(gateway: Gateway, failed: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Undo a write whose read-back failed, once, if the catalog declares how; return the record as it is then."""
    operation = gateway.actions[failed["action_type"]].get("compensation")
    if operation is None:
        return failed
    action_id = failed["action_id"]
    key = f"{action_id}:compensation"  # for the ERP and the evidence only; ``execution`` keeps the write's key
    refs = failed["execution"]["erp_refs"]
    data = {
        "action_type": failed["action_type"],
        "erp_op": operation,
        "idempotency_key": key,
        "erp_refs": refs,
        "run_id": run_id,
    }
    try:
        gateway.erp.execute(operation, copy.deepcopy(refs), {}, case_id=failed["case_id"], idempotency_key=key)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the action stays failed and a person decides
        code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
        print(f"compensation of {action_id} failed: {code}: {exc}", file=sys.stderr, flush=True)
        chain.append(
            failed["case_id"],
            "exception",
            _GATEWAY,
            f"compensation of {failed['action_type']} FAILED"[:_SUMMARY_MAX],
            data={**data, "tool": TOOL, "code": code, "error": f"{code}: {exc}"[:_SUMMARY_MAX]},
            step_id=submission._step_label(gateway, failed),
            action_id=action_id,
        )
        return failed
    compensated = gateway.store.transition(action_id, "failed", "compensated")
    chain.append(
        compensated["case_id"],
        "compensation",
        _GATEWAY,
        f"compensated {compensated['action_type']}: {operation}"[:_SUMMARY_MAX],
        data=data,
        step_id=submission._step_label(gateway, compensated),
        action_id=action_id,
    )
    return compensated

