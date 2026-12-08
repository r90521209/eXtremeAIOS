"""Declarative condition evaluator (docs/decisions.md D28, docs/specs/gateway.md section 5).

``evaluate(condition, facts, *, on_missing, rules=None)`` evaluates the restricted condition
structure used by approval gates (``when``) and process steps (``skip_when``)::

    {all: [clause, ...]}  or  {any: [clause, ...]}
    clause = {fact: <path>, op: <op>, value: <literal>}
           | {fact: <path>, op: <op>, value_from: rules.<path>}

Operators: eq, ne, gt, gte, lt, lte, in. Facts come from three sources (payload, derived,
case) addressed by dotted paths over dict keys. Nothing is ever executed: operators are
fixed if-branches and every string is compared literally.

Missing facts (D28): a fact that is absent, null, behind a missing or non-dict intermediate
level, or from a source not present in ``facts`` is "missing". The result of such a clause is
exactly ``on_missing``, which the caller MUST pass (keyword-only, no default):

- approval gates pass ``on_missing=True`` (missing data means a human must approve);
- ``skip_when`` passes ``on_missing=False`` (missing data means the step is not skipped).

Missing takes precedence over type and operator checks. 0, "" and False are real values.

Numbers (int, float, ``Decimal``) are compared exactly as ``Decimal``; a float is converted
through ``str()``, so it stands for its shortest decimal form and not its binary value. Nothing
is rounded before a comparison. NaN and infinities are not comparable.

Everything else that is wrong (illegal structure, unknown source or operator, unresolvable
``value_from``, type mismatch between fact and comparison value) raises ``ConditionError``
regardless of ``on_missing``. The evaluator never turns such an error into True or False.

Caller responsibility (wiring is out of scope here): the tracker rule layer must treat a
``ConditionError`` as "skip not allowed" and reject (INVALID_TRANSITION); the gateway must
treat it as "require human approval" or reject, never as "no approval needed".
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

__all__ = ["ClauseResult", "ConditionError", "Evaluation", "evaluate"]

_FACT_PATH = r"(payload|derived|case)\.[a-z0-9_.]+"
_RULES_PATH = r"rules\.[a-z0-9_.]+"
_OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "in")
_ORDERING_OPS = ("gt", "gte", "lt", "lte")
_MISSING = object()


class ConditionError(ValueError):
    """The condition, a path, a threshold or a fact type is invalid (fail closed)."""


@dataclass(frozen=True)
class ClauseResult:
    """Outcome of one clause, for the policy_evaluation evidence."""

    position: str  # e.g. "all[0]"
    fact: str
    op: str
    expected: Any  # literal value, or the resolved value_from
    expected_source: str | None  # the value_from path, or None for a literal
    actual: Any  # None when missing
    result: bool
    missing: bool


@dataclass(frozen=True)
class Evaluation:
    result: bool
    mode: str  # "all" or "any"
    clauses: tuple[ClauseResult, ...]


def _type_class(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "number"
    if isinstance(value, float):
        # NaN and +-inf make ordering comparisons silently False: not comparable (fail closed).
        return "number" if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return "number" if value.is_finite() else None
    if isinstance(value, str):
        return "str"
    return None


def _exact(value: Any) -> Any:
    """A number as ``Decimal`` (a float through ``str()``); strings and booleans unchanged."""
    if _type_class(value) != "number":
        return value
    return Decimal(str(value)) if isinstance(value, float) else Decimal(value)


def _check_path(path: Any, pattern: str, where: str, what: str) -> list[str]:
    if not isinstance(path, str) or re.fullmatch(pattern, path) is None:
        raise ConditionError(f"{where}: invalid {what} path {path!r}")
    parts = path.split(".")
    if any(p == "" or p.startswith("_") for p in parts):
        raise ConditionError(f"{where}: invalid {what} path {path!r}")
    return parts


def _lookup(root: Any, parts: list[str]) -> Any:
    cur = root
    for part in parts:
        if not isinstance(cur, Mapping) or part not in cur:
            return _MISSING
        cur = cur[part]
    return _MISSING if cur is None else cur


def _check_threshold(op: str, value: Any, where: str) -> None:
    if op == "in":
        if not isinstance(value, list) or not value:
            raise ConditionError(f"{where}: 'in' needs a non-empty list value")
        if any(_type_class(v) is None for v in value):
            raise ConditionError(f"{where}: 'in' list may only hold numbers, strings, booleans")
        return
    cls = _type_class(value)
    if cls is None:
        raise ConditionError(f"{where}: comparison value must be a number, string or boolean")
    if op in _ORDERING_OPS and cls != "number":
        raise ConditionError(f"{where}: {op} needs a numeric comparison value")


def _compare(op: str, actual: Any, expected: Any, where: str) -> bool:
    acls = _type_class(actual)
    if acls is None:
        raise ConditionError(f"{where}: fact value of type {type(actual).__name__} is not comparable")
    if op in _ORDERING_OPS:
        if acls != "number":
            raise ConditionError(f"{where}: {op} needs a numeric fact value")
        actual, expected = _exact(actual), _exact(expected)
        if op == "gt":
            return bool(actual > expected)
        if op == "gte":
            return bool(actual >= expected)
        if op == "lt":
            return bool(actual < expected)
        return bool(actual <= expected)
    candidates = expected if op == "in" else [expected]
    if any(_type_class(c) != acls for c in candidates):
        raise ConditionError(f"{where}: fact value type does not match the comparison value")
    actual = _exact(actual)
    equal = any(actual == _exact(c) for c in candidates)
    return not equal if op == "ne" else equal


def _parse(condition: Any) -> tuple[str, list[Any]]:
    if not isinstance(condition, dict):
        raise ConditionError("condition must be a mapping")
    if len(condition) != 1 or next(iter(condition)) not in ("all", "any"):
        raise ConditionError("condition must have exactly one key: all or any")
    mode = next(iter(condition))
    clauses = condition[mode]
    if not isinstance(clauses, list) or not clauses:
        raise ConditionError(f"{mode} must be a non-empty list")
    return mode, clauses


def evaluate(
    condition: Any,
    facts: Mapping[str, Any],
    *,
    on_missing: bool,
    rules: Mapping[str, Any] | None = None,
) -> Evaluation:
    """Evaluate ``condition`` over ``facts``; see the module docstring."""
    if not isinstance(on_missing, bool):
        raise ConditionError("on_missing must be a bool")
    mode, clauses = _parse(condition)
    if not isinstance(facts, Mapping):
        raise ConditionError("facts must be a mapping")

    # Pass 1: validate the whole structure so no configuration error is masked by the facts.
    plan = []
    for i, clause in enumerate(clauses):
        where = f"{mode}[{i}]"
        if not isinstance(clause, dict):
            raise ConditionError(f"{where}: clause must be a mapping")
        if set(clause) not in ({"fact", "op", "value"}, {"fact", "op", "value_from"}):
            raise ConditionError(
                f"{where}: clause needs fact, op and exactly one of value / value_from"
            )
        parts = _check_path(clause["fact"], _FACT_PATH, where, "fact")
        op = clause["op"]
        if not isinstance(op, str) or op not in _OPS:
            raise ConditionError(f"{where}: unknown operator {op!r}")
        source: str | None = None
        if "value_from" in clause:
            source = clause["value_from"]
            rparts = _check_path(source, _RULES_PATH, where, "value_from")
            if not isinstance(rules, Mapping):
                raise ConditionError(f"{where}: value_from needs rules")
            expected = _lookup(rules, rparts[1:])
            if expected is _MISSING:
                raise ConditionError(f"{where}: value_from {source!r} not found in rules")
        else:
            expected = clause["value"]
        _check_threshold(op, expected, where)
        plan.append((where, clause["fact"], parts, op, expected, source))

    # Pass 2: evaluate every clause (no short-circuit, the evidence lists all of them).
    results = []
    for where, fact, parts, op, expected, source in plan:
        actual = _lookup(facts, parts)
        if actual is _MISSING:
            results.append(ClauseResult(where, fact, op, expected, source, None, on_missing, True))
        else:
            outcome = _compare(op, actual, expected, where)
            results.append(ClauseResult(where, fact, op, expected, source, actual, outcome, False))
    flags = [r.result for r in results]
    return Evaluation(all(flags) if mode == "all" else any(flags), mode, tuple(results))
