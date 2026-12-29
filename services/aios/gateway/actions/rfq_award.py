"""Action ``rfq.award``: the comparison of the quotes is computed by the gateway from ERP documents.

Derived facts (all read by the approval gate):

- ``awarded_amount_twd``: quantity times quoted unit price over the RFQ lines;
- ``is_lowest_total_cost``: no usable quote of the RFQ is cheaper;
- ``quotes_received``: the usable quotes of the RFQ (complete, received by the deadline, still valid);
- ``price_vs_last_purchase_pct``: the total against the last purchase prices (standard cost if none), in percent;
- ``meets_needed_by``: the quoted delivery date is not later than the requisition's needed-by date.

A value that cannot be computed is ``None``; a missing fact counts as met in the gate.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"rfq_id": _TEXT, "quote_id": _TEXT, "rationale": {"type": "string"}},
    "required": ["rfq_id", "quote_id", "rationale"],
    "additionalProperties": False,
}

_NONE = {
    "awarded_amount_twd": None,
    "is_lowest_total_cost": None,
    "quotes_received": None,
    "price_vs_last_purchase_pct": None,
    "meets_needed_by": None,
}


def _documents(payload: Mapping[str, Any], erp: Any) -> tuple[Any, Any]:
    rfq = read(erp.get_document("rfq", payload["rfq_id"]), "document")
    quote = read(erp.get_document("supplier_quote", payload["quote_id"]), "document")
    return rfq, quote


def _complete(rfq: Mapping[str, Any], quote: Mapping[str, Any]) -> bool:
    quoted = {line["material_id"]: number(line["qty"]) for line in quote["lines"]}
    return all(quoted.get(line["material_id"], Decimal(0)) >= number(line["qty"]) for line in rfq["lines"])


def _in_time(rfq: Mapping[str, Any], quote: Mapping[str, Any], erp: Any) -> bool:
    return quote["received_at"][:10] <= rfq["quote_deadline"] and erp.today().isoformat() <= quote["valid_until"]


def _total(rfq: Mapping[str, Any], quote: Mapping[str, Any]) -> Decimal:
    price = {line["material_id"]: number(line["unit_price"]) for line in quote["lines"]}
    return money(sum((number(line["qty"]) * price[line["material_id"]] for line in rfq["lines"]), Decimal(0)))


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    rfq, quote = _documents(payload, erp)
    if rfq is None or quote is None or quote["rfq_id"] != rfq["id"]:
        return dict(_NONE)
    try:
        if not _complete(rfq, quote):
            return dict(_NONE)
        amount = _total(rfq, quote)
        others = read(erp.search_documents("supplier_quote", {"rfq_id": rfq["id"]}, 100), "documents")
        usable = [q for q in others if _complete(rfq, q) and _in_time(rfq, q, erp)]
        last = Decimal(0)
        for line in rfq["lines"]:
            material = read(erp.get_material(line["material_id"]), "material")
            price = material["last_purchase_price_twd"]
            last += number(line["qty"]) * number(material["std_cost_twd"] if price is None else price)
        event = read(erp.get_document("sourcing_event", rfq["sourcing_event_id"]), "document")
        requisition = read(erp.get_document("purchase_requisition", event["requisition_id"]), "document")
        return {
            "awarded_amount_twd": amount,
            "is_lowest_total_cost": all(amount <= _total(rfq, q) for q in usable),
            "quotes_received": len(usable),
            "price_vs_last_purchase_pct": money((amount - last) / last * 100),
            "meets_needed_by": quote["delivery_date"] <= requisition["needed_by"],
        }
    except (InvalidOperation, ZeroDivisionError, KeyError, TypeError, ValueError):
        return dict(_NONE)


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    rfq, quote = _documents(payload, erp)
    belongs = rfq is not None and quote is not None and quote["rfq_id"] == rfq["id"]
    valid = belongs and rfq["status"] == "sent" and _in_time(rfq, quote, erp)
    complete = belongs and _complete(rfq, quote)
    supplier = read(erp.get_supplier(quote["supplier_id"]), "supplier") if belongs else None
    active = supplier is not None and supplier["status"] == "active" and not supplier["purchasing_block"]
    rationale = bool(payload["rationale"].strip())
    return [
        InvariantResult(
            "quote_valid",
            valid,
            "" if valid else "the quote is not a valid quote, received by the deadline, of an RFQ that is still open",
        ),
        InvariantResult("quote_complete", complete, "" if complete else "the quote does not cover every RFQ line"),
        InvariantResult(
            "supplier_still_active", active, "" if active else "the quoting supplier is not active or is blocked"
        ),
        InvariantResult("rationale_present", rationale, "" if rationale else "the rationale is empty"),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("rfq", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the RFQ is not in the ERP")
    if document.get("status") != "awarded" or document.get("awarded_quote_id") != payload["quote_id"]:
        return VerificationResult(False, "the RFQ is not awarded to the quote")
    return VerificationResult(True)
