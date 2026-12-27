"""Action ``subledger.close``: one subledger of one entity, totals read from the ERP by the gateway (R2R step 5).

``get_subledger_summary`` gives the subledger total, the balance of its control account (signed by the account
category) and the unposted documents of the period. A difference is never corrected: it goes into
``control_account_difference_twd`` (total minus balance), which the approval policy sends to a person.

``not_already_closed`` also carries the rule every R2R action has: the close run is active, belongs to the
requesting case and includes the entity (the period of the close is the run's).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import close_run, tenant_list

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": _TEXT, "entity_id": _TEXT, "subledger": _TEXT},
    "required": ["close_run_id", "entity_id", "subledger"],
    "additionalProperties": False,
}


def _summary(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    """The ERP summary of the subledger in the run's period; ``None`` when there is no run, entity or subledger."""
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    if run is None:
        return None
    result = erp.get_subledger_summary(payload["subledger"], run["period"], payload["entity_id"])
    return None if read(result, "total_twd") is None else result


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    summary = _summary(payload, erp)
    if summary is None:
        return {"subledger_total_twd": None, "control_account_balance_twd": None,
                "control_account_difference_twd": None, "unposted_documents": None}
    total = money(number(summary["total_twd"]))
    balance = money(number(summary["control_account_balance_twd"]))
    return {
        "subledger_total_twd": total,
        "control_account_balance_twd": balance,
        "control_account_difference_twd": money(total - balance),
        "unposted_documents": summary["unposted_documents"],
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    known = payload["subledger"] in (tenant_list(rules, "subledgers") or [])
    _, problem = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"), payload["entity_id"])
    summary = _summary(payload, erp)
    if not problem and (summary is None or summary["status"] == "closed"):
        problem = "the subledger is closed for the period already" if summary else "the subledger cannot be read"
    unposted = derived.get("unposted_documents")
    return [
        InvariantResult("subledger_known", known, "" if known else "the subledger is not one of the tenant subledgers"),
        InvariantResult(
            "no_unposted_documents", unposted == 0,
            "" if unposted == 0 else f"unposted documents remain in the subledger: {unposted}",
        ),
        InvariantResult("not_already_closed", not problem, problem),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    summary = _summary(payload, erp)
    if summary is None or summary["status"] != "closed":
        return VerificationResult(False, "the subledger is not closed for the period")
    record = read(erp.get_document("subledger_close", erp_refs.get("document_id")), "document")
    if record is None or (record["subledger"], record["entity_id"]) != (payload["subledger"], payload["entity_id"]):
        return VerificationResult(False, "the subledger close record does not match the request")
    if money(number(record["total_twd"])) != money(number(derived["subledger_total_twd"])):
        return VerificationResult(False, "the recorded subledger total differs from the derived total")
    return VerificationResult(True)
