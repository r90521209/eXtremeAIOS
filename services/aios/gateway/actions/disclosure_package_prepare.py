"""Action ``disclosure_package.prepare``: the schedules and notes of the disclosure (R2R step 12, XAIOS-222).

The payload holds no amount: the statements version, the names of the schedules and narrative sections
``{title, text}`` that cite figures as ``{{ref:<version id>:<key>}}``. The gateway resolves every reference from its
own ERP reads (the version's figures and the schedules as the ERP computes them now); nothing the agent reports about
a value is used.

A reference must stand on its own: one next to a digit (ASCII, full-width or a Chinese numeral), another reference
or followed by a magnitude word would read as another value, so it counts as a typed figure (D61). The rest of the
narrative goes to the shared scanner with each resolved reference replaced by a separator.

Derived facts: ``figures_total`` (references cited), ``figures_tied`` (true only when every invariant passes),
``typed_figures_found``, ``schedules_complete`` and ``content_hash`` (expires an approval when anything in the
package changed; ``None`` when the package cannot be computed).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from aios.adapters.erp.mock.read_tools import (
    REFERENCE_PATTERN,
    SCHEDULE_NAMES,
    disclosure_content,
    disclosure_content_hash,
)
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read, unwrap
from aios.gateway.actions._r2r import close_run, tenant_list
from aios.gateway.actions._typed_amounts import find_typed_amounts

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case that must own the close run of the statements version

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "statements_version_id": {"type": "string", "minLength": 1, "maxLength": 100},
        "schedule_ids": {"type": "array", "maxItems": 20, "uniqueItems": True,
                         "items": {"type": "string", "minLength": 1, "maxLength": 100}},
        "narrative_sections": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "text": {"type": "string", "minLength": 1, "maxLength": 8000},
                },
                "required": ["title", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["statements_version_id", "schedule_ids", "narrative_sections"],
    "additionalProperties": False,
}

# Schedule total -> the ledger account whose balance at the period end it must equal.
_AGING_ACCOUNTS = {"receivables_aging": "1191", "payables_aging": "2171"}
_NUMERALS = frozenset("零〇一二三四五六七八九十百千萬万億亿兆兩两廿卅壹貳贰參叁肆伍陸陆柒捌玖拾佰仟")
_WORDLIKE_NUMERALS = frozenset("參叁陸陆")  # everyday words (參見, 陸續): a numeral only next to another one
_INVISIBLE = frozenset("\u115f\u1160\u2800\u3164\uffa0")  # blank characters that are not format characters
_FILLER = r"[\s*`~]*"  # spaces and markdown emphasis, which do not separate a figure for a reader
_GLUE = ".,'’_·"  # digit group and decimal separators (not the Chinese comma, which ends a clause)
_MAGNITUDE = re.compile(
    r"[千萬万億亿兆百仟佰十拾%‰]|-?(?:k|m|mm|mn|mil|b|bn|mio|mln|tn|thousands?|millions?|billions?|trillions?|"
    r"hundreds?|grand|lakhs?|crores?)(?![a-z])",
    re.IGNORECASE,
)


def _visible(text: str) -> str:
    """``text`` as a reader sees it: invisible characters removed, full-width forms folded (but not ``，``)."""
    return "".join(
        ch if ch == "，" else unicodedata.normalize("NFKC", ch)
        for ch in text
        if not (ch in _INVISIBLE or unicodedata.category(ch) in ("Cf", "Mn", "Me")
                or (unicodedata.category(ch) == "Cc" and not ch.isspace()))
    )


def _numeral(text: str, index: int, step: int) -> bool:
    """Whether ``text[index]`` is a number character; ``step`` points away from the reference."""
    if not 0 <= index < len(text):
        return False
    ch = text[index]
    if ch in _WORDLIKE_NUMERALS:
        return 0 <= index + step < len(text) and text[index + step] in _NUMERALS
    return ch in _NUMERALS or unicodedata.category(ch).startswith("N")


def _glued(before: str, after: str) -> bool:
    """Whether what surrounds a reference would change the value a reader takes from it."""
    left = re.sub(_FILLER + "$", "", _visible(before))
    right = re.sub("^" + _FILLER, "", _visible(after))
    if left.endswith("}}") or right.startswith("{{"):
        return True  # two references side by side read as one number
    if _numeral(left, len(left) - 1, -1) or _numeral(right, 0, 1):
        return True
    if len(left) > 1 and left[-1] in _GLUE and _numeral(left, len(left) - 2, -1):
        return True
    if len(right) > 1 and right[0] in _GLUE and _numeral(right, 1, 1):
        return True
    # A unit in brackets or quotes right after a figure scales it too: "(百萬元)".
    return _MAGNITUDE.match(re.sub(r"^[\s*`~(\[{「『【〔《“‘\"']*", "", right)) is not None


def _typed_figures(field: str, known: set[str]) -> list[str]:
    found = [
        field[max(0, m.start() - 4) : m.start()] + "{{ref}}" + field[m.end() : m.end() + 4]
        for m in REFERENCE_PATTERN.finditer(field)
        if _glued(field[: m.start()], field[m.end() :])
    ]
    plain = REFERENCE_PATTERN.sub(lambda m: " | " if m[1] in known else m[0], field)
    return found + find_typed_amounts(plain)


def _schedule_problem(name: str, schedule: Mapping[str, Any], erp: Any) -> str:
    """Why one schedule does not agree with the ledger or register (``""`` when it does)."""
    period, entity = schedule["period"], schedule["entity_id"]
    values = {item["line"]: number(item["value"]) for item in schedule["lines"]}
    if name in _AGING_ACCOUNTS:
        account = _AGING_ACCOUNTS[name]
        balance = read(erp.get_account_balance(account, period, entity), "balance")
        if balance is None:
            return f"the balance of account {account} cannot be read"
        if values["total"] != number(balance):
            return f"the total of {name} ({values['total']}) differs from the balance of {account} ({balance})"
    elif name == "fixed_asset_movement":
        register = read(erp.get_subledger_summary("fixed_assets", period, entity), "total_twd")
        if register is None:
            return "the fixed asset register cannot be read"
        if values["cost_ending"] != number(register):
            return f"the ending cost ({values['cost_ending']}) differs from the fixed asset register ({register})"
    return ""


def _required_problem(payload: Mapping[str, Any], rules: Mapping[str, Any]) -> str:
    checklist = tenant_list(rules, "disclosure_checklist")
    if not checklist:
        return "the tenant disclosure checklist close.disclosure_checklist is missing"
    unknown = [name for name in checklist if name not in SCHEDULE_NAMES]
    if unknown:
        return f"the checklist names schedules that cannot be produced: {', '.join(unknown)}"
    missing = [name for name in checklist if name not in payload["schedule_ids"]]
    if missing:
        return f"schedules of the checklist are missing: {', '.join(missing)}"
    extra = [name for name in payload["schedule_ids"] if name not in checklist]
    if extra:
        return f"schedules that are not on the checklist: {', '.join(extra)}"
    return ""


def _consistency_problem(version: Mapping[str, Any] | None, erp: Any, context: Mapping[str, Any]) -> str:
    """Why the figures of the version cannot be trusted to agree with the books now (``""`` when they can)."""
    if version is None:
        return "the statements version does not exist"
    if version["status"] != "active":
        return "the statements version is not active"
    if version["case_id"] != context["case_id"]:
        return "the statements version belongs to another case"
    run, problem = close_run(erp, version["close_run_id"], context["case_id"])
    if run is None or problem:
        return problem
    if run["period"] != version["period"]:
        return "the statements version is not of the period of its close run"
    latest = read(erp.get_financial_statements(period=version["period"]), "statements")
    if latest is None or latest["version_id"] != version["version_id"]:
        return "a newer statements version exists"
    position = read(erp.get_gl_position(version["period"], version["entity_id"]), "position")
    if not version["gl_position"] or position != version["gl_position"]:
        return "the ledger changed since the statements version was generated; generate the statements again"
    return ""


def _examine(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], context: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, Any] | None, int]:
    """The problem of each invariant, the package content (``None`` if not computable) and the typed figures found."""
    version_id = payload["statements_version_id"]
    answer = erp.get_financial_statements(version_id)
    version = read(answer, "statements")
    statement_refs = [] if version is None else answer["references"]

    schedules: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    schedule_problems = [] if version is not None else ["the statements version cannot be read"]
    for name in payload["schedule_ids"] if version is not None else []:
        if name not in SCHEDULE_NAMES:
            schedule_problems.append(f"there is no schedule {name!r}")
            continue
        found = erp.get_disclosure_schedule(name, version_id)
        schedule = read(found, "schedule")
        if schedule is None:
            schedule_problems.append(f"the schedule {name} cannot be computed from the books")
            continue
        schedules.append((schedule, found["references"]))
        schedule_problems.append(_schedule_problem(name, schedule, erp))

    known = {r["ref"] for r in [*statement_refs, *(r for _, refs in schedules for r in refs)]}
    unresolved: list[str] = []
    typed: list[str] = []
    for section in payload["narrative_sections"]:
        for field in (section["title"], section["text"]):
            rest = REFERENCE_PATTERN.sub(lambda m: "" if m[1] in known else m[0], field)
            if re.search(r"\{\{|\}\}|\{ref", _visible(rest)):
                unresolved.append(section["title"][:40])
            typed += _typed_figures(field, known)

    problems = {
        "schedules_from_erp": "; ".join(filter(None, schedule_problems)),
        "figures_are_references": "" if version is not None and not unresolved else
        "references that do not resolve to the statements version or an included schedule, in: "
        + ", ".join(map(repr, unresolved or ["(the version cannot be read)"])),
        "no_typed_figures": f"typed figures or altered references: {', '.join(map(repr, typed[:5]))}" if typed else "",
        "cross_document_consistent": _consistency_problem(version, erp, context),
        "required_schedules": _required_problem(payload, rules),
    }
    content = None
    if version is not None and len(schedules) == len(payload["schedule_ids"]) and not unresolved:
        content = disclosure_content(
            version_id=version_id, statements_hash=version["content_hash"], period=version["period"],
            entity_id=version["entity_id"], statement_refs=statement_refs, schedules=schedules,
            narrative_sections=payload["narrative_sections"],
        )
    return problems, content, len(typed)


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    problems, content, typed = _examine(payload, erp, rules, context)
    return {
        "figures_total": sum(
            len(REFERENCE_PATTERN.findall(section[key]))
            for section in payload["narrative_sections"] for key in ("title", "text")
        ),
        "figures_tied": content is not None and not any(problems.values()),
        "typed_figures_found": typed,
        "schedules_complete": not problems["required_schedules"] and not problems["schedules_from_erp"],
        "content_hash": None if content is None else disclosure_content_hash(content),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    problems, _, _ = _examine(payload, erp, rules, context)
    return [InvariantResult(name, not problem, problem) for name, problem in problems.items()]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    stored = read(erp.get_document("disclosure_package", erp_refs.get("document_id")), "document")
    if stored is None:
        return VerificationResult(False, "the disclosure package is not in the ERP")
    if stored["status"] != "active" or stored["statements_version_id"] != payload["statements_version_id"]:
        return VerificationResult(False, "the package is not an active package of the statements version")
    answer = erp.get_financial_statements(stored["statements_version_id"])
    version = read(answer, "statements")
    if version is None:
        return VerificationResult(False, "the statements version of the package is not in the ERP")
    figures = {r["ref"]: r["value"] for r in answer["references"]}
    figures.update(
        (f"{version['version_id']}:schedules.{s['schedule']}.{item['line']}", item["value"])
        for s in stored["schedules"] for item in s["lines"]
    )
    if any(figures.get(r["ref"]) != r["value"] for r in stored["refs"]):
        return VerificationResult(False, "a figure of the package does not tie to the statements version or schedules")
    content = {
        "statements_version_id": stored["statements_version_id"],
        "statements_content_hash": version["content_hash"],
        "period": stored["period"],
        "entity_id": stored["entity_id"],
        "schedules": stored["schedules"],
        "narrative_sections": [{k: unwrap(v) for k, v in s.items()} for s in stored["narrative_sections"]],
        "references": stored["refs"],
        "open_items": stored["open_items"],
    }
    if disclosure_content_hash(content) != derived["content_hash"]:
        return VerificationResult(False, "the stored package is not the content that was checked")
    return VerificationResult(True)
