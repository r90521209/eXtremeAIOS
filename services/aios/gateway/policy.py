"""Autonomy levels and approval gate evaluation (docs/specs/gateway.md sections 1 and 5).

``<data root>/<tenant>/gateway/autonomy_state.json`` holds the runtime downgrades as one flat
JSON object, action type to level::

    {"quote.issue": 2, "stock.reserve": 1}

A level is an integer from 1 to 5. A missing file means no downgrade. Anything else that
cannot be understood exactly (not UTF-8 JSON, not an object, a repeated key, a level outside
1 to 5, an action type that is not in the catalogue, a read error) raises
:class:`AutonomyStateError`; it is never taken to mean "not downgraded". The file is read on
every call, so a new downgrade applies at once. This module only reads it. The gateway writes it
when it downgrades an action (:mod:`aios.gateway.downgrade`, XAIOS-229) and never raises a level
there; a person only deletes or raises entries (docs/specs/gateway.md section 1).

The effective level is the lower of the configured and the runtime level.

:func:`evaluate_gate` decides whether a human must approve and which role. A gate mode that the
effective level does not allow counts as ``required``. ``escalations`` choose the approver (the
first matching one in file order); they never lower a requirement. A missing fact makes its
clause true. A condition that cannot be evaluated raises
:class:`~aios.common.conditions.ConditionError`: there is then no decision at all, neither
"no approval needed" nor an approver. Nothing here writes evidence; the caller stores
:attr:`GateDecision.data` as the ``policy_evaluation`` record.
"""

from __future__ import annotations

import json
import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from aios.common.conditions import Evaluation, evaluate

__all__ = [
    "AUTONOMY_STATE_NAME",
    "AutonomyStateError",
    "GateDecision",
    "effective_level",
    "evaluate_gate",
    "may_decide",
    "read_autonomy_state",
]

AUTONOMY_STATE_NAME = "autonomy_state.json"


class AutonomyStateError(Exception):
    """The downgrade state exists but cannot be trusted."""


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"repeated key(s): {', '.join(repeated)}")
    return dict(pairs)


def read_autonomy_state(path: Path, action_types: Collection[str]) -> dict[str, int]:
    """Return the downgrades in ``path`` (empty if there is no such file)."""
    try:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return {}
        state = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, ValueError, RecursionError) as exc:
        raise AutonomyStateError(f"cannot read autonomy state {path}: {exc}") from exc
    if not isinstance(state, dict):
        raise AutonomyStateError(f"autonomy state {path}: expected an object of action type to level")
    for action_type, level in state.items():
        if action_type not in action_types:
            raise AutonomyStateError(f"autonomy state {path}: unknown action type '{action_type}'")
        if type(level) is not int or not 1 <= level <= 5:
            raise AutonomyStateError(
                f"autonomy state {path}: level of '{action_type}' must be an integer from 1 to 5, got {level!r}"
            )
    return state


def effective_level(configured: int, downgrade: int | None) -> int:
    """The lower of the configured level and the runtime downgrade; a downgrade never raises."""
    return configured if downgrade is None else min(configured, downgrade)


@dataclass(frozen=True)
class GateDecision:
    """Outcome of one gate evaluation."""

    approval_required: bool
    approver_role: str  # who must decide, when approval is required
    data: dict[str, Any]  # content of the policy_evaluation evidence, JSON serialisable


def _plain(value: Any) -> Any:
    """A JSON value: a ``Decimal`` is kept as its exact string, a list is copied."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _condition_data(evaluation: Evaluation) -> dict[str, Any]:
    return {
        "match": evaluation.mode,
        "result": evaluation.result,
        "clauses": [
            {
                "fact": c.fact,
                "op": c.op,
                "threshold": _plain(c.expected),
                "actual": _plain(c.actual),
                "result": c.result,
                "missing": c.missing,
            }
            for c in evaluation.clauses
        ],
    }


def evaluate_gate(
    gate: Mapping[str, Any],
    *,
    level: int,
    level_rules: Mapping[str, Any],
    policy_version: str,
    facts: Mapping[str, Any],
) -> GateDecision:
    """Evaluate one approval gate at the effective ``level`` (gateway.md section 5).

    ``facts`` holds the three sources ``payload``, ``derived`` and ``case``. ``when`` and every
    escalation are evaluated in every mode, so the evidence lists them and a bad fact is never
    passed over.
    """
    mode = gate["mode"]
    effective_mode = mode if mode in level_rules[str(level)]["allowed_gate_modes"] else "required"

    when = None
    if "when" in gate or effective_mode == "conditional":
        when = evaluate(gate.get("when"), facts, on_missing=True)
    escalations = [
        (escalation["approver_role"], evaluate(escalation["when"], facts, on_missing=True))
        for escalation in gate.get("escalations", ())
    ]
    escalated = [(index, role) for index, (role, result) in enumerate(escalations) if result.result]

    approval_required = effective_mode == "required" or (
        effective_mode == "conditional" and (when.result or bool(escalated))
    )
    approver_role = escalated[0][1] if escalated else gate["approver_role"]

    data = {
        "configured_mode": mode,
        "effective_mode": effective_mode,
        "effective_level": level,
        "policy_version": policy_version,
        "approval_required": approval_required,
        "approver_role": approver_role,
        "when": None if when is None else _condition_data(when),
        "escalations": [
            {"index": index, "approver_role": role, **_condition_data(result)}
            for index, (role, result) in enumerate(escalations)
        ],
        "matched_escalations": [{"index": index, "approver_role": role} for index, role in escalated],
    }
    return GateDecision(approval_required, approver_role, data)


def may_decide(approver_role: str, decider_roles: Collection[str]) -> bool:
    """Whether a decider holding ``decider_roles`` has the selected ``approver_role``.

    Exact membership only: no role implies another. ``approver_role`` is the one the gate
    evaluation selected, not ``gate.approver_role``. Other approval checks (self approval,
    payload hash) are not made here.
    """
    if isinstance(decider_roles, str):  # "in" on a string would match a substring
        return False
    return approver_role in decider_roles
