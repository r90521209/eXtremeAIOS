"""Action ``rfq.issue``: every supplier of the sourcing event gets the same terms, taken from ERP and policy.

The RFQ lines are copied from the requisition by the ERP writer. The payload repeats them and the deadline so
that the agent states what it intends; both are checked and a difference rejects the request:

- lines: exactly the requisition's material ids and quantities (the schema allows no price or note);
- quote_deadline: the ERP date plus ``procurement.quote_deadline_days``.

Derived fact ``recipient_count``: the number of suppliers of the sourcing event (``None`` when it cannot be read).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read, unwrap

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sourcing_event_id": _TEXT,
        "quote_deadline": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {"material_id": _TEXT, "qty": {"type": "number", "exclusiveMinimum": 0}},
                "required": ["material_id", "qty"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["sourcing_event_id", "lines", "quote_deadline"],
    "additionalProperties": False,
}


def _event(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sourcing_event", payload["sourcing_event_id"]), "document")


def _terms(lines: Any) -> list[tuple[str, Any]]:
    return sorted((line["material_id"], number(line["qty"])) for line in lines)


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    event = _event(payload, erp)
    return {"recipient_count": None if event is None else len(event["supplier_ids"])}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    event = _event(payload, erp)
    unreachable = []
    for supplier_id in event["supplier_ids"] if event else []:
        supplier = read(erp.get_supplier(supplier_id), "supplier")
        email = None if supplier is None else unwrap(supplier["contact_email"])
        if supplier is None or supplier["status"] != "active" or supplier["purchasing_block"] or not email:
            unreachable.append(supplier_id)
    recipients = event is not None and not unreachable
    requisition = (
        None if event is None else read(erp.get_document("purchase_requisition", event["requisition_id"]), "document")
    )
    deadline = (erp.today() + timedelta(days=int(rules["procurement"]["quote_deadline_days"]))).isoformat()
    if requisition is None:
        same, same_detail = False, "the requisition of the sourcing event cannot be read"
    elif _terms(payload["lines"]) != _terms(requisition["lines"]):
        same, same_detail = False, "the lines differ from the requisition lines"
    elif payload["quote_deadline"] != deadline:
        same, same_detail = False, f"the quote deadline must be {deadline} (tenant policy)"
    else:
        same, same_detail = True, ""
    # The writer generates the RFQ from the requisition; lines with anything but material and quantity are refused.
    clean = all(set(line) == {"material_id", "qty"} for line in payload["lines"])
    return [
        InvariantResult(
            "recipients_equal_shortlist",
            recipients,
            "" if recipients else f"the shortlist cannot all be invited: {', '.join(unreachable) or 'no sourcing event'}",
        ),
        InvariantResult("same_terms_to_all", same, same_detail),
        InvariantResult("no_price_disclosure", clean, "" if clean else "a line may hold only material_id and qty"),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("rfq", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the RFQ is not in the ERP")
    if document.get("status") != "sent" or document.get("sourcing_event_id") != payload["sourcing_event_id"]:
        return VerificationResult(False, "the RFQ is not a sent RFQ of the sourcing event")
    if document.get("quote_deadline") != payload["quote_deadline"] or _terms(document["lines"]) != _terms(payload["lines"]):
        return VerificationResult(False, "the RFQ terms differ from the approved request")
    return VerificationResult(True)
