"""Action ``sourcing.shortlist``: who may be asked, and whether enough are asked, decided by the gateway.

Derived facts (the approval gate reads ``single_source``):

- ``candidate_count``: the number of distinct shortlisted suppliers;
- ``min_candidates_required``: ``procurement.min_candidates`` of the tenant rules when the requisition estimate
  exceeds ``procurement.min_candidates_applies_above_twd``, else 1;
- ``single_source``: fewer candidates than required.

When the requisition cannot be read the last two are ``None``; a missing fact counts as met in the gate.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "requisition_id": _TEXT,
        "supplier_ids": {"type": "array", "minItems": 1, "uniqueItems": True, "items": _TEXT},
        "single_source_justification": {"type": ["string", "null"]},
    },
    "required": ["requisition_id", "supplier_ids", "single_source_justification"],
    "additionalProperties": False,
}


def _requisition(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("purchase_requisition", payload["requisition_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    count = len(set(payload["supplier_ids"]))
    unknown = {"candidate_count": count, "min_candidates_required": None, "single_source": None}
    requisition = _requisition(payload, erp)
    if requisition is None:
        return unknown
    try:
        policy = rules["procurement"]
        estimate = number(requisition["estimated_amount_twd"])
        above = estimate > number(policy["min_candidates_applies_above_twd"])
        required = int(policy["min_candidates"]) if above else 1
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return unknown
    return {"candidate_count": count, "min_candidates_required": required, "single_source": count < required}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    requisition = _requisition(payload, erp)
    materials = {line["material_id"] for line in requisition["lines"]} if requisition else set()
    unapproved, blocked = [], []
    for supplier_id in payload["supplier_ids"]:
        supplier = read(erp.get_supplier(supplier_id), "supplier")
        if supplier is None or supplier["status"] != "active" or not materials <= set(supplier["approved_for"]):
            unapproved.append(supplier_id)
        if supplier is None or supplier["purchasing_block"]:
            blocked.append(supplier_id)
    commitments = read(
        erp.search_documents("budget_commitment", {"requisition_id": payload["requisition_id"], "status": "committed"}),
        "documents",
    )
    approved = requisition is not None and not unapproved
    return [
        InvariantResult(
            "suppliers_approved",
            approved,
            "" if approved else f"not active approved suppliers of the requested materials: {', '.join(unapproved)}",
        ),
        InvariantResult(
            "no_blocked_supplier",
            not blocked,
            f"unknown or under a purchasing block: {', '.join(blocked)}" if blocked else "",
        ),
        InvariantResult(
            "budget_committed", bool(commitments), "" if commitments else "the requisition has no budget commitment"
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("sourcing_event", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the sourcing event is not in the ERP")
    if document.get("requisition_id") != payload["requisition_id"] or document.get("supplier_ids") != payload["supplier_ids"]:
        return VerificationResult(False, "the sourcing event does not list the same requisition and suppliers")
    return VerificationResult(True)
