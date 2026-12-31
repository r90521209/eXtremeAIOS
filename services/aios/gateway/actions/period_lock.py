"""Action ``period.lock``: the controller locks the period of a published close (R2R step 15, XAIOS-223).

The approval point is ``required``. The agent names only the close run.

- ``report_published``: a published report rests on the active sign-off of the case's active close run.
- ``nothing_posted_since_signoff``: :func:`~aios.gateway.actions._r2r.late_postings_since_signoff` is 0.

Derived facts: ``entities_locked`` (the entities of the close run whose period the write locks) and
``late_postings_since_signoff``; ``None`` when unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import read
from aios.gateway.actions._r2r import (
    SEARCH_LIMIT,
    close_run,
    late_postings_since_signoff,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case that owns the close run

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": {"type": "string", "minLength": 1, "maxLength": 100}},
    "required": ["close_run_id"],
    "additionalProperties": False,
}


def _signoff_id(payload: Mapping[str, Any], erp: Any, case_id: str) -> str | None:
    """The active sign-off of the close run; ``None`` when there is none of this case."""
    found = read(erp.search_documents(
        "statements_signoff",
        {"close_run_id": payload["close_run_id"], "case_id": case_id, "status": "active"}, SEARCH_LIMIT), "documents")
    return found[0]["id"] if len(found) == 1 else None


def _published_problem(payload: Mapping[str, Any], erp: Any, case_id: str) -> str:
    """Why no published report rests on the sign-off of this close run (``""`` when one does)."""
    _, problem = close_run(erp, payload["close_run_id"], case_id)
    if problem:
        return problem
    signoff_id = _signoff_id(payload, erp, case_id)
    if signoff_id is None:
        return "the close run has no active sign-off"
    reports = read(erp.search_documents(
        "financial_report",
        {"close_run_id": payload["close_run_id"], "status": "published"}, SEARCH_LIMIT), "documents")
    if not any(report["signoff_id"] == signoff_id for report in reports):
        return "the financial report of the signed-off close is not published"
    return ""


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    case_id = context["case_id"]
    run, problem = close_run(erp, payload["close_run_id"], case_id)
    signoff_id = _signoff_id(payload, erp, case_id)
    return {
        "entities_locked": None if run is None or problem else sorted(run["entities"]),
        "late_postings_since_signoff": (
            None if signoff_id is None else late_postings_since_signoff(erp, signoff_id, case_id)),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    late = derived["late_postings_since_signoff"]
    if late is None:
        posted = "it cannot be determined whether entries were posted since the sign-off"
    else:
        posted = "entries were posted to the period or an earlier one since the sign-off" if late else ""
    return [
        InvariantResult(name, not problem, problem)
        for name, problem in (
            ("report_published", _published_problem(payload, erp, context["case_id"])),
            ("nothing_posted_since_signoff", posted),
        )
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    if run is None or run["status"] != "completed":
        return VerificationResult(False, "the close run is not completed")
    if sorted(run["entities"]) != derived["entities_locked"]:
        return VerificationResult(False, "the close run does not cover the entities that were checked")
    for entity in run["entities"]:
        periods = read(erp.get_period(run["period"], entity), "periods")
        if not periods or periods[0]["status"] != "locked":
            return VerificationResult(False, f"the period {run['period']} of {entity} is not locked")
    return VerificationResult(True)
