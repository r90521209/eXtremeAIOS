"""``simulate_action`` after the pre-checks (docs/specs/gateway.md section 2, steps 3 to 9). CONTROL CHAIN.

:func:`simulate` runs on a started :class:`~aios.gateway.engine.Gateway`, after
``precheck_simulation`` has accepted the call. It never changes business data: the only ERP call
is ``preview``, and the only things written are the action request, its history and evidence.

Order, and what each step may use:

1. ``derive`` (action module): every fact that matters is computed here from the ERP and the
   business rules. The agent's payload is handed over as a copy and is never merged into the
   result; whatever amount the agent wrote is neither used nor trusted. The result must hold
   exactly the fields ``actions.yaml`` declares.
2. ``check_invariants``: each declared invariant is reported once. A declared invariant that is
   not reported counts as failed; an undeclared, duplicated or malformed result is a fault of the
   module (``INTERNAL_ERROR``). Every failure carries a sentence a person can read.
3. Approval point (:meth:`Gateway.evaluate_gate`): facts are ``payload`` (agent input), ``derived``
   (step 1 only) and ``case`` (the facts of the case work item, read from the tracker). Whether
   approval is required depends only on ``approval_required``; the approver role is not looked at.
   A policy that cannot be evaluated (``ConditionError``, ``AutonomyStateError``) rejects the
   request with ``approval_required`` true; it is never read as "no approval".
4. ``preview`` (ERP adapter), only when every invariant passed and the policy was evaluated; the
   case id is the one the pre-checks verified, not anything in the payload. An ERP that refuses
   the data (:class:`PreviewRejected`) rejects the request.
5. ``payload_hash`` is the SHA-256 of the canonical JSON of the payload.
6. The request is stored as ``simulated`` or ``rejected``, then the ``simulation`` and
   ``policy_evaluation`` evidence is written (store first, as the spec orders). If the evidence
   cannot be written the call fails with the same error as before; a ``simulated`` request is
   then moved to ``expired`` (tried twice; ``expired`` is excluded from the step completeness
   check), a ``rejected`` one stays. If both attempts fail the request stays ``simulated``
   without evidence; that is logged as ``SIMULATED-WITHOUT-EVIDENCE action_id=<id>``, and
   ``submit_action`` refuses such a record (XAIOS-109 added that check to the submission pre-check).

Failures before the request exists create nothing: ``ERP_UNAVAILABLE`` (also ``TIMEOUT`` and
``TRACKER_UNAVAILABLE``) is passed on; anything else, including a missing action module, becomes
``INTERNAL_ERROR`` with an ``exception`` evidence record (best effort; the error stands even if
the record cannot be written). Derived values are stored and returned as JSON: a ``Decimal``
becomes its exact string, while the approval point compares the exact ``Decimal``.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import math
import sys
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NoReturn

from aios.common import clock
from aios.common.conditions import ConditionError
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.common.ids import canonical_json, new_ulid
from aios.evidence import chain
from aios.evidence.sources import ActionSource, StepSource
from aios.gateway.policy import AutonomyStateError, GateDecision

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway

__all__ = ["PreviewRejected", "simulate"]

TOOL = "simulate_action"
ERP_PREVIEW_ID = "erp_preview"  # invariant_results entry that carries an ERP refusal
_PASS_THROUGH = frozenset({"ERP_UNAVAILABLE", "TIMEOUT", "TRACKER_UNAVAILABLE", "NOT_IMPLEMENTED"})
_SUMMARY_MAX = 400


class PreviewRejected(Exception):
    """The ERP adapter refuses the previewed change for an integrity reason (``check``: which rule)."""

    def __init__(self, check: str, message: str) -> None:
        super().__init__(message)
        self.check = check


class _Fault(Exception):
    """A fault of the gateway's own parts (module, adapter, store); becomes INTERNAL_ERROR."""


def _fault(message: str) -> NoReturn:
    raise _Fault(message)


def _short(text: str) -> str:
    return text if len(text) <= _SUMMARY_MAX else text[: _SUMMARY_MAX - 3] + "..."


def _json_value(value: Any, where: str) -> Any:
    """``value`` as plain JSON data; a ``Decimal`` becomes its exact string."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            _fault(f"{where} is a Decimal that is not finite")
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _fault(f"{where} is NaN or infinite")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_value(item, f"{where}[{i}]") for i, item in enumerate(value)]
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            _fault(f"{where} has a key that is not a string")
        return {key: _json_value(item, f"{where}.{key}") for key, item in value.items()}
    _fault(f"{where} is a {type(value).__name__}, which is not JSON data")


def _load_module(action_type: str) -> Any:
    name = f"aios.gateway.actions.{action_type.replace('.', '_')}"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:  # the module exists but one of its imports does not
            raise
        _fault(f"there is no action module for {action_type}")
    for function in ("derive", "check_invariants"):
        if not callable(getattr(module, function, None)):
            _fault(f"the action module of {action_type} has no {function}")
    return module


def _context(module: Any, gateway: Gateway, case_id: str | None) -> dict[str, Any]:
    """Extra arguments for a module that declares ``NEEDS_CONTEXT = True`` (XAIOS-203; only the R2R close actions).

    ``context`` holds the case id, a copy of the case facts as read from the tracker now, the tracker rules layer
    (read-only use: ``search_items``), a copy of the agent roster (XAIOS-207: who may review), a copy of the process
    definitions, the completeness check's read-only sources and a read of all action records (XAIOS-253: the audit
    package). Every module that asks for context gets all of them; the others are called exactly as before.
    """
    if getattr(module, "NEEDS_CONTEXT", False) is not True:
        return {}
    if case_id is None:
        _fault("the action module needs the case, but no case id was given")
    return {"context": {"case_id": case_id, "case_facts": copy.deepcopy(dict(_case_facts(gateway, case_id))),
                        "tracker": gateway.tracker, "roster": copy.deepcopy(dict(gateway.roster)),
                        "processes": copy.deepcopy(dict(gateway.config.processes)), "step_source": StepSource(),
                        "action_source": ActionSource(gateway.store), "requests": gateway.store.list_all}}


def _erp_facts(module: Any, gateway: Gateway, payload: Mapping[str, Any], case_id: str) -> dict[str, Any]:
    """What a module adds for the ERP write and its preview only (``erp_facts``); never stored or answered."""
    facts = getattr(module, "erp_facts", None)
    if facts is None:
        return {}
    extra = _context(module, gateway, case_id)
    return dict(facts(copy.deepcopy(payload), gateway.erp, copy.deepcopy(gateway.business_rules), **extra))


def _derive(
    module: Any, action: Mapping[str, Any], gateway: Gateway, payload: Mapping[str, Any], case_id: str | None = None
) -> dict[str, Any]:
    extra = _context(module, gateway, case_id)
    result = module.derive(copy.deepcopy(payload), gateway.erp, copy.deepcopy(gateway.business_rules), **extra)
    if not isinstance(result, Mapping):
        _fault("derive did not return a mapping")
    declared = list(action.get("derived") or [])
    missing = [name for name in declared if name not in result]
    extra = sorted(str(name) for name in result if name not in declared)
    if missing or extra:
        _fault(f"derive must return exactly the declared fields; missing: {missing}, undeclared: {extra}")
    return dict(result)


def _invariants(
    module: Any,
    action: Mapping[str, Any],
    gateway: Gateway,
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    case_id: str | None = None,
) -> list[dict[str, Any]]:
    """One entry per declared invariant, in declaration order, every failure with a detail."""
    extra = _context(module, gateway, case_id)
    reported = module.check_invariants(
        copy.deepcopy(payload), copy.deepcopy(dict(derived)), gateway.erp, copy.deepcopy(gateway.business_rules), **extra
    )
    if not isinstance(reported, (list, tuple)):
        _fault("check_invariants did not return a list")
    declared = {entry["id"]: entry.get("rule", "") for entry in action.get("invariants") or []}
    seen: dict[str, tuple[bool, str]] = {}
    for index, entry in enumerate(reported):
        if isinstance(entry, Mapping):
            name, passed, detail = entry.get("id"), entry.get("passed"), entry.get("detail", "")
        else:
            name, passed, detail = (getattr(entry, attr, None) for attr in ("id", "passed", "detail"))
        if not isinstance(name, str) or name not in declared:
            _fault(f"check_invariants result {index} names an invariant that is not declared: {name!r}")
        if name in seen:
            _fault(f"check_invariants reported {name} more than once")
        if type(passed) is not bool:
            _fault(f"check_invariants result for {name} has no boolean 'passed'")
        if detail is None:
            detail = ""
        if not isinstance(detail, str):
            _fault(f"check_invariants result for {name} has a detail that is not text")
        seen[name] = (passed, detail.strip())
    results = []
    for name, rule in declared.items():
        if name not in seen:
            results.append(
                {
                    "id": name,
                    "passed": False,
                    "detail": f"The check for '{name}' did not report a result, so it counts as failed ({rule}).",
                }
            )
            continue
        passed, detail = seen[name]
        entry = {"id": name, "passed": passed}
        if not passed:
            entry["detail"] = detail or f"The invariant '{name}' failed: {rule}."
        elif detail:
            entry["detail"] = detail
        results.append(entry)
    return results


def _positive_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) and value > 0


def _exception_type(
    gateway: Gateway,
    step: Mapping[str, Any],
    action_type: str,
    invariant_results: list[dict[str, Any]],
    derived: Mapping[str, Any],
) -> str | None:
    """The exception the process definition declares for a failed invariant of this action, else ``None``.

    A declaration with ``derived_fact`` applies only when that fact is a number above 0: an unknown (``None``) or
    zero value means the invariant failed for another reason, such as a wrong id (XAIOS-330).
    """
    failed = {entry["id"] for entry in invariant_results if not entry["passed"]}
    definition = gateway.config.processes[step["process_id"]]["steps"][step["step_id"]]
    for declared in definition.get("invariant_exceptions") or []:
        if declared["action"] != action_type or declared["invariant"] not in failed:
            continue
        if "derived_fact" in declared and not _positive_number(derived.get(declared["derived_fact"])):
            continue
        return str(declared["exception_type"])
    return None


def _case_facts(gateway: Gateway, case_id: str) -> Mapping[str, Any]:
    """The facts of the case work item, read from the tracker now."""
    item = gateway.tracker.get_item(case_id)["item"]
    if not isinstance(item, Mapping) or item.get("type") != "case" or item.get("id") != case_id:
        _fault("the tracker did not return the case work item")
    facts = item.get("facts")
    if facts is None:
        return {}
    if not isinstance(facts, Mapping):
        _fault("the case facts are not an object")
    return facts


def _shown(clause: Mapping[str, Any]) -> bool:
    """Only gateway-computed values may be shown to a person: payload and case text is not ours."""
    return str(clause["fact"]).startswith("derived.")


def _safe(clause: Mapping[str, Any]) -> dict[str, Any]:
    return dict(clause) if _shown(clause) else {**clause, "actual": None}


def _clause_text(source: str, clause: Mapping[str, Any]) -> str:
    text = f"{source}: {clause['fact']} {clause['op']} {clause['threshold']}"
    if clause["missing"]:
        return f"{text} (the fact is missing, which counts as met)"
    if not _shown(clause):
        return f"{text} (the value is not shown here)"
    return f"{text} (actual {clause['actual']})"


def _gate_summary(decision: GateDecision) -> tuple[dict[str, Any], list[str]]:
    """The ``gate`` field of the record and the sentences of ``approval_reason``."""
    data = decision.data
    matched: list[dict[str, Any]] = []
    reasons: list[str] = []
    if decision.approval_required:
        if data["effective_mode"] == "required":
            if data["configured_mode"] != data["effective_mode"]:
                reasons.append(
                    f"gate mode '{data['configured_mode']}' is not allowed at autonomy level "
                    f"{data['effective_level']}, so approval is required"
                )
            else:
                reasons.append("the gate mode is 'required'")
        elif data["when"] is not None:
            for clause in data["when"]["clauses"]:
                if clause["result"]:
                    matched.append({"source": "when", **_safe(clause)})
                    reasons.append(_clause_text("when", clause))
        for escalation in data["matched_escalations"]:
            detail = data["escalations"][escalation["index"]]
            for clause in detail["clauses"]:
                if clause["result"]:
                    source = f"escalation[{escalation['index']}] -> {escalation['approver_role']}"
                    matched.append({"source": source, **_safe(clause)})
                    reasons.append(_clause_text(source, clause))
    gate = {
        "mode": data["effective_mode"],
        "approval_required": decision.approval_required,
        "approver_role": decision.approver_role,
        "matched_clauses": matched,
        "autonomy_level": data["effective_level"],
    }
    return gate, reasons


def _expire_untraced(gateway: Gateway, action_id: str) -> None:
    """Expire a ``simulated`` request whose evidence failed; the transition is tried twice.

    ``expired`` is excluded from the step completeness check, so the request cannot be used. If
    both attempts fail the request stays ``simulated`` without evidence: the gap is now closed in
    submit by XAIOS-109 (it refuses a simulated record without simulation evidence). It is reported on stderr as
    ``SIMULATED-WITHOUT-EVIDENCE action_id=<id>``.
    """
    last: Exception | None = None
    for _ in range(2):
        try:
            gateway.store.transition(action_id, "simulated", "expired")
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
    print(
        f"SIMULATED-WITHOUT-EVIDENCE action_id={action_id}: evidence failed and the request could not "
        f"be expired ({type(last).__name__}: {last})",
        file=sys.stderr,
        flush=True,
    )


def _hash(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _append(case_id: str, kind: str, actor: str, summary: str, data: dict[str, Any], step_id: Any, action_id: Any) -> None:
    chain.append(
        case_id,
        kind,
        {"type": "agent", "id": actor},
        _short(summary),
        data=data,
        step_id=step_id,
        action_id=action_id,
    )


def _log_exception(
    gateway: Gateway, step: Mapping[str, Any], actor: str, run_id: str, action_type: str, error: BaseException
) -> None:
    """Best effort: the failure of the call stands even if this record cannot be written."""
    try:
        _append(
            step["case_id"],
            "exception",
            actor,
            f"{TOOL} failed with INTERNAL_ERROR for {action_type}",
            {
                "tool": TOOL,
                "code": "INTERNAL_ERROR",
                "action_type": action_type,
                "actor": actor,
                "run_id": run_id,
                "error": _short(f"{type(error).__name__}: {error}"),
            },
            step.get("step_id"),
            None,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"exception evidence not written ({TOOL}, {action_type}): {exc}", file=sys.stderr, flush=True)


def _internal(error: BaseException) -> ToolError:
    print(f"{TOOL} failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    return ToolError(
        "INTERNAL_ERROR",
        "The gateway could not simulate this action, so nothing was simulated. Open an exception work item.",
    )


def simulate(
    gateway: Gateway,
    actor: str,
    run_id: str,
    case_id: str,
    step_item_id: str,
    action_type: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Simulate one action; ``precheck_simulation`` runs first and its refusals pass unchanged."""
    step = gateway.precheck_simulation(actor, run_id, case_id, step_item_id, action_type, payload)
    case_id = step["case_id"]  # the one the pre-checks verified
    try:
        return _simulate(gateway, step, actor, run_id, case_id, step_item_id, action_type, payload)
    except ToolError as exc:
        if exc.code in _PASS_THROUGH:
            raise
        _log_exception(gateway, step, actor, run_id, action_type, exc)
        raise _internal(exc) from exc
    except Exception as exc:
        _log_exception(gateway, step, actor, run_id, action_type, exc)
        raise _internal(exc) from exc


def _simulate(
    gateway: Gateway,
    step: Mapping[str, Any],
    actor: str,
    run_id: str,
    case_id: str,
    step_item_id: str,
    action_type: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    action = gateway.actions[action_type]
    stored_payload = json.loads(canonical_json(payload))
    payload_hash = _hash(stored_payload)

    module = _load_module(action_type)
    derived_facts = _derive(module, action, gateway, stored_payload, case_id)
    derived = _json_value(derived_facts, "derived")
    invariant_results = _invariants(module, action, gateway, stored_payload, derived_facts, case_id)
    invariants_ok = all(entry["passed"] for entry in invariant_results)

    case_facts = _case_facts(gateway, case_id)
    gate: dict[str, Any]
    policy_data: dict[str, Any]
    try:
        decision = gateway.evaluate_gate(
            action_type, payload=stored_payload, derived=derived_facts, case=case_facts
        )
    except (ConditionError, AutonomyStateError) as exc:
        policy_ok = False
        approval_required = True
        reason = f"The approval policy could not be evaluated ({type(exc).__name__}); approval is required."
        approval_reasons = [reason]
        gate = {"approval_required": True}
        policy_data = {
            "approval_required": True,
            "policy_version": gateway.approvals["policy_version"],
            "error": {"type": type(exc).__name__, "message": _short(str(exc))},
        }
    else:
        policy_ok = True
        approval_required = decision.approval_required
        gate, approval_reasons = _gate_summary(decision)
        policy_data = decision.data

    effect_preview: dict[str, Any] = {}
    preview_rejection: dict[str, str] | None = None
    if invariants_ok and policy_ok:
        try:
            preview = gateway.erp.preview(
                action["erp_op"], copy.deepcopy(stored_payload),
                {**copy.deepcopy(derived_facts), **_erp_facts(module, gateway, stored_payload, case_id)},
                case_id=case_id,
            )
        except PreviewRejected as exc:
            preview_rejection = {"check": exc.check, "message": _short(str(exc))}
            invariant_results.append(
                {
                    "id": ERP_PREVIEW_ID,
                    "passed": False,
                    "detail": f"The ERP refused this data ({exc.check}): {_short(str(exc))}",
                }
            )
        else:
            if not isinstance(preview, Mapping):
                _fault("the ERP preview is not an object")
            effect_preview = _json_value(preview, "effect_preview")

    state = "simulated" if invariants_ok and policy_ok and preview_rejection is None else "rejected"
    now = clock.now().isoformat()
    record = {
        "action_id": new_ulid(),
        "tenant_id": get_context().tenant,
        "case_id": case_id,
        "step_item_id": step_item_id,
        "action_type": action_type,
        "actor": actor,
        "run_id": run_id,
        "state": state,
        "payload": stored_payload,
        "payload_hash": payload_hash,
        "derived": derived,
        "invariant_results": invariant_results,
        "policy_version": gateway.approvals["policy_version"],
        "gate": gate,
        "created_at": now,
    }
    stored = gateway.store.create(record)  # store first, then evidence (gateway.md section 2 step 8, D34)
    try:
        _write_evidence(step, stored, run_id, policy_data, policy_ok, preview_rejection)
    except Exception as exc:
        if stored["state"] == "simulated":
            _expire_untraced(gateway, stored["action_id"])
        if isinstance(exc, ToolError):
            raise
        raise _internal(exc) from exc

    response = {
        "action_id": stored["action_id"],
        "state": stored["state"],
        "payload_hash": stored["payload_hash"],
        "derived": stored["derived"],
        "invariant_results": stored["invariant_results"],
        "approval_required": approval_required,
        "approval_reason": approval_reasons,
        "effect_preview": effect_preview,
    }
    if stored["state"] == "rejected":
        exception_type = _exception_type(gateway, step, action_type, stored["invariant_results"], derived_facts)
        if exception_type is not None:
            response["exception_type"] = exception_type
    return response


def _write_evidence(
    step: Mapping[str, Any],
    stored: Mapping[str, Any],
    run_id: str,
    policy_data: dict[str, Any],
    policy_ok: bool,
    preview_rejection: Mapping[str, str] | None,
) -> None:
    case_id, step_id, action_id = stored["case_id"], step.get("step_id"), stored["action_id"]
    action_type, actor = stored["action_type"], stored["actor"]
    outcome = "could not be evaluated" if not policy_ok else f"approval_required={policy_data['approval_required']}"
    _append(
        case_id,
        "policy_evaluation",
        actor,
        f"policy evaluation for {action_type}: {outcome}",
        {"action_type": action_type, "run_id": run_id, **policy_data},
        step_id,
        action_id,
    )
    data: dict[str, Any] = {
        "action_type": action_type,
        "payload_hash": stored["payload_hash"],
        "state": stored["state"],
        "derived": stored["derived"],
        "invariant_results": stored["invariant_results"],
        "run_id": run_id,
    }
    if preview_rejection is not None:
        data["erp_rejection"] = dict(preview_rejection)
    _append(case_id, "simulation", actor, f"simulated {action_type}: {stored['state']}", data, step_id, action_id)
