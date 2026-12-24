"""Action ``budget.commit``: the budget position and the requester's authority, computed by the gateway.

Derived facts (the approval gate reads ``over_budget`` and ``requester_limit_exceeded``):

- ``estimated_amount_twd``: the estimate stored on the requisition (itself a gateway derived fact);
- ``budget_remaining_twd``: budget minus committed minus spent of the cost center BEFORE this commitment;
- ``over_budget``: the estimate is more than the remaining budget;
- ``requester_limit_exceeded``: the estimate is more than the requester's authority limit.

When the requisition, cost center or requester cannot be read every derived value is ``None``; a missing fact
counts as met in the gate, so a commitment that cannot be assessed needs the budget owner's approval.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"requisition_id": {"type": "string", "minLength": 1}},
    "required": ["requisition_id"],
    "additionalProperties": False,
}

_NONE = {"estimated_amount_twd": None, "budget_remaining_twd": None, "over_budget": None, "requester_limit_exceeded": None}


def _requisition(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("purchase_requisition", payload["requisition_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    requisition = _requisition(payload, erp)
    if requisition is None:
        return dict(_NONE)
    requester = read(erp.get_requester(requisition["requester_id"]), "requester")
    budget = erp.get_budget(requisition["cost_center"])
    remaining = read(budget, "remaining_twd")
    if requester is None or remaining is None:
        return dict(_NONE)
    try:
        estimate = money(number(requisition["estimated_amount_twd"]))
        available = money(number(remaining))
        limit = number(requester["authority_limit_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return dict(_NONE)
    return {
        "estimated_amount_twd": estimate,
        "budget_remaining_twd": available,
        "over_budget": estimate > available,
        "requester_limit_exceeded": estimate > limit,
    }


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    requisition = _requisition(payload, erp)
    if requisition is None:
        open_, detail = False, "the requisition does not exist"
    elif requisition.get("status") != "open":
        open_, detail = False, f"the requisition status is {requisition.get('status')!r}, not open"
    elif read(erp.search_documents("budget_commitment", {"requisition_id": payload["requisition_id"]}), "documents"):
        open_, detail = False, "the requisition already has a budget commitment"
    else:
        open_, detail = True, ""
    if requisition is None:
        period_open, period_detail = False, "the budget period cannot be checked without the requisition"
    else:
        year = str(erp.today().year)
        period_open = read(erp.get_budget(requisition["cost_center"], year), "budget_twd") is not None
        period_detail = "" if period_open else f"the cost center has no open budget period {year}"
    return [
        InvariantResult("requisition_open", open_, detail),
        InvariantResult("period_open", period_open, period_detail),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    commitment = read(erp.get_document("budget_commitment", erp_refs.get("document_id")), "document")
    if commitment is None:
        return VerificationResult(False, "the budget commitment is not in the ERP")
    if commitment.get("requisition_id") != payload["requisition_id"] or commitment.get("status") != "committed":
        return VerificationResult(False, "the budget commitment does not belong to the requisition or is not committed")
    before, estimate = derived.get("budget_remaining_twd"), derived.get("estimated_amount_twd")
    if before is None or estimate is None or money(number(commitment["amount_twd"])) != money(number(estimate)):
        return VerificationResult(False, "the commitment amount differs from the derived estimate")
    after = read(erp.get_budget(commitment["cost_center"]), "remaining_twd")
    if after is None or money(number(after)) > money(number(before) - number(estimate)):
        return VerificationResult(False, "the remaining budget did not decrease by the committed amount")
    return VerificationResult(True)
