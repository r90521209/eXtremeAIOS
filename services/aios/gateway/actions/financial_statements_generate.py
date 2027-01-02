"""Action ``financial_statements.generate``: the four statements of one entity from the ledger (R2R step 11, XAIOS-228).

The gateway computes the statements itself from its own reads (trial balance and account mapping) with the one
calculation of the ERP read tools, and compares them line by line with what the ERP computes (``source_is_ledger``).
The agent supplies no amount: only whether to compare (which the tenant policy ``close.comparison`` decides, D57) and
the explanations of material variances.

A variance explanation is ``{line, text, evidence}``: ``line`` is a balance sheet or income statement line key
(``balance_sheet.inventory``), ``evidence`` lists ids (see :func:`_exists`) that must all exist, and ``text`` refers to figures as ``{{ref:<statement>.<line>[.comparison|.change]}}`` (no version id: the
version does not exist yet) and holds no typed amount. At least one id must name a ledger entry behind the change of the
line (:func:`_related`, D78, D83); the sign-off asks the same.

Derived facts (``content_hash`` expires an approval when anything in the content changed, D55):
``tie_out_failures``, ``unmapped_accounts``, ``material_variance_count``, ``unexplained_material_variances`` (the
approval gate) and ``content_hash``. All are ``None`` when the statements cannot be computed.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock.read_common import DOC_TABLES
from aios.adapters.erp.mock.read_tools import (
    STATEMENT_NAMES,
    calculate_statements,
    statement_lines,
    statement_references,
    statements_content_hash,
)
from aios.common.errors import ToolError
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import read, unwrap
from aios.gateway.actions._r2r import SEARCH_LIMIT, close_run, previous_period
from aios.gateway.actions._typed_amounts import find_typed_amounts

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "variance_thresholds", "verify"]

NEEDS_CONTEXT = True  # the case's close.period (comparison and scope) and the tracker (cited cases)

_COMPARISONS = ("none", "prior_period", "prior_year_same_period")
_REFERENCE = re.compile(r"\{\{ref:([^{}]*)\}\}")
_PERIOD_PATTERN = "^[0-9]{4}-(0[1-9]|1[0-2])$"

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "close_run_id": {"type": "string", "minLength": 1},
        "comparison_period": {"type": ["string", "null"], "pattern": _PERIOD_PATTERN},
        "variance_explanations": {
            "type": ["array", "null"],
            "maxItems": 50,
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "string", "minLength": 1, "maxLength": 100},
                    "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "evidence": {"type": "array", "maxItems": 20,
                                 "items": {"type": "string", "pattern": "^\\S{1,100}$"}},
                },
                "required": ["line", "text", "evidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["close_run_id", "comparison_period", "variance_explanations"],
    "additionalProperties": False,
}


def variance_thresholds(rules: Mapping[str, Any]) -> tuple[Decimal, Decimal] | None:
    """``(percent, amount)`` of the tenant variance rule; ``None`` when either is missing or not a number >= 0."""
    close = rules.get("close")
    found = []
    for key in ("variance_threshold_pct", "variance_threshold_twd"):
        value = close.get(key) if isinstance(close, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return None
        found.append(Decimal(str(value)))
    return found[0], found[1]


def _case_period(context: Mapping[str, Any]) -> str | None:
    close = context["case_facts"].get("close")
    period = close.get("period") if isinstance(close, Mapping) else None
    return period if isinstance(period, str) and re.fullmatch(_PERIOD_PATTERN, period) else None


def _comparison_problem(payload: Mapping[str, Any], rules: Mapping[str, Any], context: Mapping[str, Any]) -> str:
    """Why the payload's comparison period is not the one the policy asks for (``""`` when it is)."""
    close = rules.get("close")
    policy = close.get("comparison") if isinstance(close, Mapping) else None
    if policy not in _COMPARISONS:
        return f"the tenant policy close.comparison is missing or unknown; it must be one of {', '.join(_COMPARISONS)}"
    period = _case_period(context)
    if period is None:
        return "the case fact close.period is missing or malformed"
    expected = None
    if policy == "prior_period":
        expected = previous_period(period)
    elif policy == "prior_year_same_period":
        expected = f"{int(period[:4]) - 1}-{period[5:]}"
    if payload["comparison_period"] != expected:
        return f"close.comparison is {policy}, so comparison_period of {period} must be {expected or 'null'}"
    if expected is not None and variance_thresholds(rules) is None:
        return "the variance thresholds of the tenant policy are missing or not numbers"
    return ""


def _compute(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], context: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, list[str], str]:
    """The content and unmapped accounts from the gateway's own reads, or why they cannot be computed."""
    run, problem = close_run(erp, payload["close_run_id"], context["case_id"])
    if run is None or problem:
        return None, [], problem
    if len(run["entities"]) != 1:
        return None, [], "the close run does not cover exactly one entity"
    if run["period"] != _case_period(context):
        return None, [], "the period of the close run is not the case period"
    entity = run["entities"][0]

    def trial_balance(upto: str) -> list[dict[str, Any]]:
        lines = read(erp.get_trial_balance(upto, entity), "lines")
        if lines is None:
            raise ToolError("NOT_FOUND", f"the trial balance of {entity} through {upto} cannot be read")
        return lines  # type: ignore[no-any-return]

    mapping = read(erp.get_account_mapping(), "mapping")
    if mapping is None:
        return None, [], "the account mapping cannot be read"
    content, unmapped = calculate_statements(
        trial_balance, mapping, entity_id=entity, period=run["period"], comparison_period=payload["comparison_period"],
        variance_explanations=payload["variance_explanations"], thresholds=variance_thresholds(rules),
    )
    return content, unmapped, ""


def _exists(
    reference: str, content: Mapping[str, Any], entries: list[dict[str, Any]], erp: Any, tracker: Any
) -> bool:
    """Whether ``reference`` names a journal, a ledger entry or its reference, an ERP document, a statements version,
    the calculation basis of a journal of the period or a case."""
    if read(erp.get_journal(reference), "journal") is not None:
        return True
    if any(reference in (entry["entry_no"], entry["reference_id"]) for entry in entries):
        return True
    if any(read(erp.get_document(kind, reference), "document") is not None for kind in DOC_TABLES):
        return True
    if read(erp.get_financial_statements(reference), "statements") is not None:
        return True
    journals = read(erp.search_journals(content["period"], content["entity_id"], limit=SEARCH_LIMIT), "journals")
    if any(journal["basis_document_id"] == reference for journal in journals or []):
        return True
    try:
        item = tracker.get_item(reference)["item"]
    except ToolError as exc:
        if exc.code in ("NOT_FOUND", "SCHEMA_VIOLATION"):  # no such work item
            return False
        raise
    return item.get("type") == "case"


def _line_accounts(line: str, mapping: list[dict[str, Any]]) -> set[str]:
    """The accounts behind a statement line; what is earned but not closed has every revenue and expense account."""
    if line == "balance_sheet.unclosed_net_income":
        return {m["account_id"] for m in mapping if m["category"] in ("revenue", "expense")}
    return {m["account_id"] for m in mapping if m["line"] == line.partition(".")[2]}


def _related(
    reference: str, line: str, accounts: set[str], content: Mapping[str, Any], entries: list[dict[str, Any]]
) -> bool:
    """Whether ``reference`` is the number or the source document of a ledger entry behind the change of ``line``: the
    company of the statements, an account of the line, and a period that makes the difference (D78, D83).

    A balance changes by the entries after the comparison period, through the period. An income statement line holds one
    period, so the entries of either period count. Without a comparison only the period itself counts. The case, the
    run and the documents of the close are never the reference of an entry, so they do not count; its journals do.
    """
    period, compared = content["period"], content["comparison_period"]

    def makes_the_difference(posted: str) -> bool:
        if line.startswith("income_statement."):
            return posted in (period, compared)
        return (compared or previous_period(period)) < posted <= period  # type: ignore[no-any-return]

    return any(
        reference in (entry["entry_no"], entry["reference_id"]) and entry["account_id"] in accounts
        and entry["entity_id"] == content["entity_id"] and makes_the_difference(entry["period"])
        for entry in entries
    )


def _explanation_problem(
    explanation: Mapping[str, Any], content: Mapping[str, Any], erp: Any, context: Mapping[str, Any]
) -> str:
    """Why one explanation is not acceptable (``""`` when it is)."""
    keys = {key for key, _ in statement_references(dict(content))}
    line, text, evidence = explanation["line"], explanation["text"], explanation["evidence"]
    if line not in statement_lines() or line not in keys:
        return f"{line!r} is not a balance sheet or income statement line"
    if not text.strip():
        return f"the explanation of {line} is empty"
    if any(found not in keys for found in _REFERENCE.findall(text)) or "{{" in _REFERENCE.sub("", text):
        return f"the explanation of {line} has a reference that does not resolve to this version"
    typed = find_typed_amounts(text)
    if typed:
        return f"the explanation of {line} has typed amounts; use {{{{ref:...}}}} references"
    if not evidence:
        return f"the explanation of {line} cites no evidence"
    entries, mapping = read(erp.get_gl_entries(), "entries"), read(erp.get_account_mapping(), "mapping")
    if entries is None or mapping is None:
        return f"the ledger entries behind {line} cannot be read"
    missing = [r for r in evidence if not _exists(r, content, entries, erp, context["tracker"])]
    if missing:
        return f"the explanation of {line} cites evidence that does not exist: {', '.join(missing)}"
    accounts = _line_accounts(line, mapping)
    if not any(_related(reference, line, accounts, content, entries) for reference in evidence):
        period, compared = content["period"], content["comparison_period"]
        if not compared:
            when = f"of {period}"
        elif line.startswith("income_statement."):
            when = f"of {compared} or {period}"
        else:
            when = f"after {compared}, through {period}"
        return (f"the explanation of {line} cites no ledger entry behind its change ({when}): cite the entry_no or the "
                f"reference_id of an entry on account {', '.join(sorted(accounts))} (get_gl_entries); "
                "the close case, its run and its documents do not count")
    return ""


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    content, unmapped, _ = _compute(payload, erp, rules, context)
    if content is None:
        return dict.fromkeys(("tie_out_failures", "unmapped_accounts", "material_variance_count",
                              "unexplained_material_variances", "content_hash"))
    material = content["material_variances"]
    if _comparison_problem(payload, rules, context):
        material = None  # not knowing what to compare is not the same as nothing material
    unexplained = None
    if material is not None:
        explained = {
            item["line"] for item in payload["variance_explanations"] or []
            if not _explanation_problem(item, content, erp, context)
        }
        unexplained = sum(1 for variance in material if variance["line"] not in explained)
    return {
        "tie_out_failures": [tie["id"] for tie in content["tie_outs"] if not tie["passed"]],
        "unmapped_accounts": unmapped,
        "material_variance_count": None if material is None else len(material),
        "unexplained_material_variances": unexplained,
        "content_hash": statements_content_hash(content),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    comparison = _comparison_problem(payload, rules, context)
    content, unmapped, problem = _compute(payload, erp, rules, context)
    failures: list[str] | None = None
    if content is None:
        source = mapped = ties = problem
        explanations = problem if payload["variance_explanations"] else ""
    else:
        erp_lines = read(
            erp.get_statement_calculation(content["period"], content["entity_id"], content["comparison_period"]),
            "statements")
        source = "" if erp_lines == content["statements"] else \
            "the statement lines of the ERP differ from the trial balance through the account mapping"
        mapped = f"accounts without a statement line: {', '.join(unmapped)}" if unmapped else ""
        failures = [tie["id"] for tie in content["tie_outs"] if not tie["passed"]]
        ties = f"tie-out checks failed: {', '.join(failures)}" if failures else ""
        found = (_explanation_problem(item, content, erp, context) for item in payload["variance_explanations"] or [])
        explanations = "; ".join(filter(None, found))
    return [
        InvariantResult("comparison_matches_policy", not comparison, comparison),
        InvariantResult("source_is_ledger", not source, source),
        InvariantResult("no_unmapped_accounts", not mapped, mapped),
        InvariantResult("tie_outs_pass", not ties, ties),
        InvariantResult("explanations_cite_evidence", not explanations, explanations),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    answer = erp.get_financial_statements(erp_refs.get("document_id"))
    stored = read(answer, "statements")
    if stored is None:
        return VerificationResult(False, "the statements version is not in the ERP")
    tie_outs = answer["tie_outs"]
    if stored["status"] != "active" or stored["close_run_id"] != payload["close_run_id"]:
        return VerificationResult(False, "the statements version is not an active version of the close run")
    if len(tie_outs) != 3 or not all(tie["passed"] for tie in tie_outs):
        return VerificationResult(False, "not every tie-out check of the version passed")
    content = {
        "period": stored["period"],
        "entity_id": stored["entity_id"],
        "comparison_period": stored["comparison_period"],
        "statements": {name: stored[name] for name in STATEMENT_NAMES},
        "tie_outs": tie_outs,
        "material_variances": stored["material_variances"],
        "variance_explanations": [
            {**item, "text": unwrap(item["text"])} for item in stored["variance_explanations"]
        ],
    }
    if statements_content_hash(content) != derived["content_hash"]:
        return VerificationResult(False, "the stored content is not the content that was checked")
    return VerificationResult(True)
