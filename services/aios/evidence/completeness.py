"""Step evidence completeness (docs/04-control-tower.md section 6, rules R1..R7; XAIOS-31).

``check_step(case_id, step_id, *, tracker, gateway, processes) -> CompletenessResult`` compares
three sources: the evidence chain, the tracker's step work item and the gateway's action
requests. It is read-only: it writes no file and never calls ``spool.ingest`` (principle 3). It
has no tenant or data directory parameter; the tenant comes from the run context
(principle 7). Which rules apply and which case facts a skipped step must cite come from the
process configuration passed in as ``processes`` (``Config.processes``; principle 9). Kind and
``data`` field names below are platform evidence structure and live in this one place; the
writers (gateway, tracker, agents; T05, T06) must use exactly these fields.

Rules (``rule`` is one of ``CHAIN``, ``R1``..``R7``):

- CHAIN: the chain is broken (``chain.verify``), or a record or blob cannot be read after the
  verification; nothing else is evaluated. ``data`` is always read with its blob expanded
  (``chain.full_data``, XAIOS-297).
- R1: ``work_item_change`` with ``data.operation == "claim_item"`` (not needed for a skipped
  step) and one with ``data.to_status == "done"`` or ``to_status == "cancelled"`` with
  ``data.outcome == "skipped"``.
- R2: a ``decision`` whose ``actor.type`` is ``agent``.
- R3: every action of the step has simulation, policy_evaluation, approval, execution and
  verification records (matched by ``record.action_id``). Actions in status rejected, denied
  or expired are not counted for R3/R4 (decision C3).
- R4: every ``approval`` record: ``data.decision == "approved"`` needs ``decided_by``,
  ``decider_role`` and a time-zone aware ISO 8601 ``decided_at``; ``"auto_by_policy"`` needs
  ``gate_mode`` in ``off|conditional|required`` and ``policy_version``; any other value is a
  missing ``decision``. Approvals of the step with no ``action_id`` get the same field checks
  (message "步驟 <step> 有未綁定動作的 approval 紀錄,缺少 <field>"); a well-formed unbound
  approval is not reported. They are listed after the action-bound R4 items, in chain order.
- R5: each gateway-written and tracker-written record of the step has the ``tool_call`` that
  caused it (D69, table in ``docs/specs/evidence-service.md`` section 3): same case chain, same
  ``run_id``, the full tool name and the same ids, taken from the call arguments (``data.keys``)
  or from ``data.response_keys`` (D67). A missing, empty or non-string id never matches. There
  is no exemption: a record whose kind or operation is not in the table is a gap. A voided
  simulation does not say which call voided it, so ``submit_action`` or ``execute_action`` is
  accepted (only ``cancel_action`` for a cancellation). R5 checks presence, not count or order.
  Only for a record no ``tool_call`` matches, a ``tool_intent`` (spooled by the guard before the
  call, D72) may stand in: same chain, run, tool name and ids, and a ``tool_use_id`` that no
  ``tool_call`` of the run has. It has no response, so ``simulate_action`` is matched by
  ``step_item_id`` + ``action_type`` and ``create_item`` by the record's step.
- R6: only if the step config says ``verification: independent``: the latest
  ``independent_review`` of the step has ``data.verdict == "pass"`` (decision C2).
- R7: a skipped step (tracker cancelled / outcome skipped, or a skip record in the chain) has a
  ``decision`` that cites a fact path of the step's ``skip_when``, either as a string in
  ``data.data_refs`` or as a record ref ``{"type": "case_fact", "id": <path>}`` (decision C1).

``UnknownStep`` (ValueError) is raised if the tracker does not know the case or the step is not
in the case's process; the evidence server maps it to an error code (T02-4, not here).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from aios.evidence import chain

__all__ = [
    "ActionRequest",
    "ActionSource",
    "CompletenessResult",
    "StepItem",
    "StepSource",
    "UnknownStep",
    "check_step",
]

_log = logging.getLogger(__name__)

# Platform evidence structure (shared with the writers of these records).
KIND_WORK_ITEM_CHANGE = "work_item_change"
KIND_DECISION = "decision"
KIND_TOOL_CALL = "tool_call"
KIND_TOOL_INTENT = "tool_intent"
KIND_REVIEW = "independent_review"
KIND_APPROVAL = "approval"
ACTION_KINDS = ("simulation", "policy_evaluation", "approval", "execution", "verification")
GATEWAY_KINDS = frozenset((*ACTION_KINDS, "compensation"))
TRACKER_KINDS = frozenset((KIND_WORK_ITEM_CHANGE, "exception"))
TOOL_SIMULATE = "mcp__gateway__simulate_action"
TOOL_SUBMIT = "mcp__gateway__submit_action"
TOOL_EXECUTE = "mcp__gateway__execute_action"
TOOL_CANCEL = "mcp__gateway__cancel_action"
TRACKER_TOOL_PREFIX = "mcp__tracker__"
# Where a tool_call keeps the ids it can be matched by: call arguments or created ids (D67).
ARGS, RESPONSE = "keys", "response_keys"
# Tracker records by ``data.operation``: written by an agent tool of the same name ...
OP_CREATE = "create_item"
AGENT_OPERATIONS = frozenset(("claim_item", "transition_item", "add_comment"))
# ... or by the gateway while the agent calls one of its tools.
GATEWAY_OPERATIONS = {
    "link_action": TOOL_SUBMIT,
    "create_approval": TOOL_SUBMIT,
    "await_approval": TOOL_SUBMIT,
    "expire_approval": TOOL_CANCEL,
}
EXECUTE_KINDS = frozenset(("execution", "verification", "compensation"))
STATE_EXPIRED, CANCELLED_REASON = "expired", "cancelled by "
F_OPERATION, OP_CLAIM = "operation", "claim_item"
F_TO_STATUS, STATUS_DONE, STATUS_CANCELLED = "to_status", "done", "cancelled"
F_OUTCOME, OUTCOME_SKIPPED = "outcome", "skipped"
F_DECISION, DECISION_HUMAN, DECISION_AUTO = "decision", "approved", "auto_by_policy"
F_DECIDED_BY, F_DECIDER_ROLE, F_DECIDED_AT = "decided_by", "decider_role", "decided_at"
F_GATE_MODE, F_POLICY_VERSION = "gate_mode", "policy_version"
GATE_MODES = frozenset(("off", "conditional", "required"))
F_VERDICT, VERDICT_PASS = "verdict", "pass"
F_DATA_REFS, F_TOOL_NAME, F_TOOL_USE_ID = "data_refs", "tool_name", "tool_use_id"
VERIFICATION_INDEPENDENT = "independent"
EXCLUDED_ACTION_STATUSES = frozenset(("rejected", "denied", "expired"))
SKIPPED_TRACKER_STATUS = frozenset((STATUS_CANCELLED, OUTCOME_SKIPPED))

RULES = ("CHAIN", "R1", "R2", "R3", "R4", "R5", "R6", "R7")


class UnknownStep(ValueError):
    """The case or the step is not known (the evidence server maps this in T02-4)."""


@dataclass(frozen=True, slots=True)
class StepItem:
    """The tracker's work item of one step."""

    item_id: str
    status: str
    outcome: str | None = None
    action_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ActionRequest:
    """One gateway action request."""

    action_id: str
    action: str  # action name from the process config, e.g. "quote.issue"
    status: str
    step_item_id: str | None = None


class StepSource(Protocol):
    """What the check needs from the tracker."""

    def process_id(self, case_id: str) -> str | None:
        """Process of the case, or None if the case is unknown."""

    def step_item(self, case_id: str, step_id: str) -> StepItem | None:
        """The step's work item, or None if it has not been created yet."""


class ActionSource(Protocol):
    """What the check needs from the gateway."""

    def requests_for_step_item(self, step_item_id: str) -> Sequence[ActionRequest]:
        """Requests whose ``step_item_id`` is the given work item."""

    def get_request(self, action_id: str) -> ActionRequest | None:
        """One request, or None if the gateway does not know it."""


@dataclass(frozen=True, slots=True)
class CompletenessResult:
    complete: bool
    missing: tuple[tuple[str, str], ...] = ()  # (rule, message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "missing": [{"rule": r, "message": m} for r, m in self.missing],
        }


def _data(record: dict[str, Any]) -> dict[str, Any]:
    """The record's full data, kept on the record: a blob is read once, and only if a rule looks at it."""
    record["data"] = chain.full_data(record)
    return record["data"]


def _present(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _aware_iso(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _is_done_or_skipped(data: dict[str, Any]) -> bool:
    if data.get(F_TO_STATUS) == STATUS_DONE:
        return True
    return data.get(F_TO_STATUS) == STATUS_CANCELLED and data.get(F_OUTCOME) == OUTCOME_SKIPPED


def _skip_fact_paths(step_cfg: Mapping[str, Any]) -> set[str]:
    skip = step_cfg.get("skip_when")
    if not isinstance(skip, Mapping):
        return set()
    paths: set[str] = set()
    for clauses in skip.values():
        for clause in clauses or ():
            if isinstance(clause, Mapping) and isinstance(clause.get("fact"), str):
                paths.add(clause["fact"])
    return paths


def _action_set(
    case_id: str,
    step_id: str,
    item: StepItem | None,
    records: list[dict[str, Any]],
    gateway: ActionSource,
) -> list[tuple[str, ActionRequest | None]]:
    """Union of tracker action ids, gateway requests of the item and chain action ids."""
    ordered: list[str] = list(dict.fromkeys(item.action_ids)) if item else []
    known: dict[str, ActionRequest] = {}
    extra: set[str] = set()
    if item is not None:
        for req in gateway.requests_for_step_item(item.item_id):
            known[req.action_id] = req
            extra.add(req.action_id)
    for rec in records:
        aid = rec.get("action_id")
        if rec.get("step_id") == step_id and isinstance(aid, str) and rec["kind"] in GATEWAY_KINDS:
            extra.add(aid)
    ordered += sorted(extra - set(ordered))
    result: list[tuple[str, ActionRequest | None]] = []
    for aid in ordered:
        result.append((aid, known.get(aid) or gateway.get_request(aid)))
    return result


def _label(aid: str, req: ActionRequest | None) -> str:
    return f"動作 {aid} ({req.action if req else 'unknown'})"


def _approval_gaps(data: dict[str, Any]) -> list[str]:
    decision = data.get(F_DECISION)
    if decision == DECISION_HUMAN:
        missing = [f for f in (F_DECIDED_BY, F_DECIDER_ROLE) if not _present(data.get(f))]
        if not _aware_iso(data.get(F_DECIDED_AT)):
            missing.append(F_DECIDED_AT)
    elif decision == DECISION_AUTO:
        missing = []
        if data.get(F_GATE_MODE) not in GATE_MODES:
            missing.append(F_GATE_MODE)
        if not _present(data.get(F_POLICY_VERSION)):
            missing.append(F_POLICY_VERSION)
    else:
        missing = [F_DECISION]
    return missing


@dataclass(frozen=True, slots=True)
class _Call:
    """A ``tool_call`` that would explain a record: full tool name and the ids it must carry."""

    tool: str
    source: str  # ARGS or RESPONSE
    keys: tuple[tuple[str, Any], ...]

    def __str__(self) -> str:
        ids = ", ".join(f"{self.source}.{name}={value}" for name, value in self.keys)
        return f"{self.tool} ({ids})"


def _expected_calls(rec: dict[str, Any], item: StepItem | None, gateway: ActionSource) -> list[_Call]:
    """The calls of which one must have caused the record; empty if it is not in the R5 table."""
    kind, data, aid = rec["kind"], _data(rec), rec.get("action_id")
    by_action = (("action_id", aid),)
    if kind in TRACKER_KINDS:
        operation = data.get(F_OPERATION)
        if operation == OP_CREATE:
            return [_Call(TRACKER_TOOL_PREFIX + OP_CREATE, RESPONSE, (("item_id", data.get("item_id")),))]
        if kind == KIND_WORK_ITEM_CHANGE:
            if not isinstance(operation, str):
                return []
            if operation in AGENT_OPERATIONS:
                return [_Call(TRACKER_TOOL_PREFIX + operation, ARGS, (("item_id", data.get("item_id")),))]
            tool = GATEWAY_OPERATIONS.get(operation)
            return [_Call(tool, ARGS, (("action_id", data.get("action_id")),))] if tool else []
        # Exceptions of the gateway carry the tool that failed.
        if data.get("tool") == "execute_action":
            return [_Call(TOOL_EXECUTE, ARGS, by_action)]
        if data.get("tool") == "simulate_action":
            # No request exists, so the action type can only come from the record.
            keys = (("step_item_id", item.item_id if item else None), ("action_type", data.get("action_type")))
            return [_Call(TOOL_SIMULATE, ARGS, keys)]
        return []
    if kind == "simulation" and data.get("state") == STATE_EXPIRED:
        reason = data.get("reason")
        cancelled = isinstance(reason, str) and reason.startswith(CANCELLED_REASON)
        tools = (TOOL_CANCEL,) if cancelled else (TOOL_SUBMIT, TOOL_EXECUTE)
        return [_Call(tool, ARGS, by_action) for tool in tools]
    if kind in ("simulation", "policy_evaluation"):
        calls = [_Call(TOOL_SIMULATE, RESPONSE, by_action)]
        request = gateway.get_request(aid) if isinstance(aid, str) else None
        if request is not None:  # for a failed call, whose response has no action_id
            keys = (("step_item_id", request.step_item_id), ("action_type", request.action))
            calls.append(_Call(TOOL_SIMULATE, ARGS, keys))
        return calls
    if kind == KIND_APPROVAL:
        if data.get(F_DECISION) == DECISION_AUTO:
            return [_Call(TOOL_SUBMIT, ARGS, by_action)]
        # A person's decision is recorded when the agent calls execute_action.
        if data.get(F_DECISION) in (DECISION_HUMAN, "rejected"):
            return [_Call(TOOL_EXECUTE, ARGS, by_action)]
        return []
    return [_Call(TOOL_EXECUTE, ARGS, by_action)] if kind in EXECUTE_KINDS else []


def _caused_by(call: _Call, record: dict[str, Any]) -> bool:
    data = _data(record)
    if data.get(F_TOOL_NAME) != call.tool:
        return False
    found = data.get(call.source)
    if not isinstance(found, dict):
        return False
    if call.tool == TOOL_SIMULATE and call.source == ARGS:
        # step_item_id + action_type only stand in when the response reports no action_id.
        response = data.get(RESPONSE)
        if isinstance(response, dict) and "action_id" in response:
            return False
    return all(_present(value) and found.get(name) == value for name, value in call.keys)


def _intended(call: _Call, record: dict[str, Any]) -> _Call:
    """The expected call as a ``tool_intent`` can show it (D72).

    ``create_item`` reports its item id only in the response, so the intent is matched by step.
    ``simulate_action`` needs no change: its argument-keyed call is already among the expected ones.
    """
    if call.tool == TRACKER_TOOL_PREFIX + OP_CREATE:
        return _Call(call.tool, ARGS, (("step_id", record.get("step_id")),))
    return call


def _unanswered(intents: list[dict[str, Any]], calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The intents that may stand in: a call that has a ``tool_call`` is judged by that alone (D72)."""
    answered = [_data(c).get(F_TOOL_USE_ID) for c in calls]
    return [
        i for i in intents
        if _present(_data(i).get(F_TOOL_USE_ID)) and _data(i)[F_TOOL_USE_ID] not in answered
    ]


def check_step(
    case_id: str,
    step_id: str,
    *,
    tracker: StepSource,
    gateway: ActionSource,
    processes: Mapping[str, Mapping[str, Any]],
) -> CompletenessResult:
    """Check the evidence of one step against rules R1..R7; a broken chain is never complete."""
    pid = tracker.process_id(case_id)
    steps = (processes.get(pid) or {}).get("steps") if pid is not None else None
    if pid is None or not isinstance(steps, Mapping) or step_id not in steps:
        raise UnknownStep(f"unknown step: case_id={case_id!r} step_id={step_id!r} process_id={pid!r}")
    step_cfg: Mapping[str, Any] = steps[step_id]

    verdict = chain.verify(case_id)
    if not verdict.ok:
        message = f"證據鏈在第 {verdict.break_line} 行斷裂({verdict.reason}),無法判定完整性"
        return CompletenessResult(False, (("CHAIN", message),))

    try:
        return _check_records(case_id, step_id, step_cfg, tracker, gateway)
    except chain.ChainBroken as exc:  # a file damaged or removed after the verification
        _log.error("evidence of case %s unreadable after verification: %s", case_id, exc.message)
        # Fixed text: the error can name a file path of the server, and an agent reads this message.
        return CompletenessResult(False, (("CHAIN", "證據在驗證後無法讀取,無法判定完整性"),))


def _check_records(
    case_id: str, step_id: str, step_cfg: Mapping[str, Any], tracker: StepSource, gateway: ActionSource
) -> CompletenessResult:
    """Rules R1..R7 on the records of a verified chain."""
    all_records = chain.read(case_id)
    records = [r for r in all_records if r.get("step_id") == step_id]
    item = tracker.step_item(case_id, step_id)
    out: dict[str, list[str]] = {rule: [] for rule in RULES}

    changes = [_data(r) for r in records if r["kind"] == KIND_WORK_ITEM_CHANGE]
    chain_skipped = any(
        d.get(F_TO_STATUS) == STATUS_CANCELLED and d.get(F_OUTCOME) == OUTCOME_SKIPPED for d in changes
    )
    tracker_skipped = item is not None and (
        item.status in SKIPPED_TRACKER_STATUS or item.outcome == OUTCOME_SKIPPED
    )
    skipped = chain_skipped or tracker_skipped

    # R1
    if not skipped and not any(d.get(F_OPERATION) == OP_CLAIM for d in changes):
        out["R1"].append(f"步驟 {step_id} 缺少認領的 work_item_change 紀錄")
    if not any(_is_done_or_skipped(d) for d in changes):
        out["R1"].append(f"步驟 {step_id} 缺少完成或略過的 work_item_change 紀錄")

    # R2
    decisions = [r for r in records if r["kind"] == KIND_DECISION]
    if not any((r.get("actor") or {}).get("type") == "agent" for r in decisions):
        out["R2"].append(f"步驟 {step_id} 缺少代理的 decision 紀錄")

    # R3 and R4
    for aid, req in _action_set(case_id, step_id, item, all_records, gateway):
        if req is not None and req.status in EXCLUDED_ACTION_STATUSES:
            continue
        label = _label(aid, req)
        if req is None:
            out["R3"].append(f"{label} 在閘道找不到動作請求")
        mine = [r for r in all_records if r.get("action_id") == aid]
        have = {r["kind"] for r in mine}
        for kind in ACTION_KINDS:
            if kind not in have:
                out["R3"].append(f"{label} 缺少 {kind} 紀錄")
        for rec in mine:
            if rec["kind"] == KIND_APPROVAL:
                out["R4"].extend(
                    f"{label} 的 approval 紀錄缺少 {field}" for field in _approval_gaps(_data(rec))
                )
    # R4 for approvals of this step bound to no action (lead interpretation of "every approval
    # is checked": same field rules; a well-formed unbound approval is not reported).
    for rec in records:
        if rec["kind"] == KIND_APPROVAL and not rec.get("action_id"):
            out["R4"].extend(
                f"步驟 {step_id} 有未綁定動作的 approval 紀錄,缺少 {field}"
                for field in _approval_gaps(_data(rec))
            )

    # R5
    calls: dict[Any, list[dict[str, Any]]] = {}
    intents: dict[Any, list[dict[str, Any]]] = {}
    for rec in all_records:
        if rec["kind"] == KIND_TOOL_CALL:
            calls.setdefault(rec.get("run_id"), []).append(rec)
        elif rec["kind"] == KIND_TOOL_INTENT:
            intents.setdefault(rec.get("run_id"), []).append(rec)
    for rec in records:
        if rec["kind"] not in GATEWAY_KINDS | TRACKER_KINDS:
            continue
        expected = _expected_calls(rec, item, gateway)
        same_run = calls.get(rec.get("run_id"), [])
        if not any(_caused_by(call, found) for call in expected for found in same_run) and not any(
            _caused_by(_intended(call, rec), found)
            for call in expected
            for found in _unanswered(intents.get(rec.get("run_id"), []), same_run)
        ):
            wanted = " 或 ".join(str(call) for call in expected) or "無(種類或操作不在 R5 對應表)"
            out["R5"].append(
                f"紀錄 {rec['record_id']} ({rec['kind']}) 對不到同一 run_id ({rec.get('run_id')}) 的 tool_call,"
                f"預期 {wanted}"
            )

    # R6
    if step_cfg.get("verification") == VERIFICATION_INDEPENDENT:
        reviews = [r for r in records if r["kind"] == KIND_REVIEW]
        if not reviews or _data(reviews[-1]).get(F_VERDICT) != VERDICT_PASS:
            out["R6"].append(f"步驟 {step_id} 缺少結論為 pass 的 independent_review 紀錄")

    # R7
    if skipped:
        paths = _skip_fact_paths(step_cfg)
        cited = any(
            isinstance(ref, str) and ref in paths
            for r in decisions
            for ref in (_data(r).get(F_DATA_REFS) if isinstance(_data(r).get(F_DATA_REFS), list) else [])
        ) or any(
            isinstance(ref, dict) and ref.get("type") == "case_fact" and ref.get("id") in paths
            for r in decisions
            for ref in (r.get("refs") if isinstance(r.get("refs"), list) else [])
        )
        if not cited:
            out["R7"].append(f"略過的步驟 {step_id} 缺少引用案件事實的 decision 紀錄")

    missing = tuple((rule, msg) for rule in RULES for msg in out[rule])
    return CompletenessResult(not missing, missing)
