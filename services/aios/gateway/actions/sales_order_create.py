"""Action ``sales_order.create``: deviation from the source quotation, computed by the gateway."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "customer_id": _TEXT,
        "source_document_id": _TEXT,
        "payment_terms": _TEXT,
        "requested_date": {"type": ["string", "null"]},
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "product_id": _TEXT,
                    "qty": {"type": "number", "exclusiveMinimum": 0},
                    "unit_price": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["product_id", "qty", "unit_price"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["customer_id", "source_document_id", "payment_terms", "requested_date", "lines"],
    "additionalProperties": False,
}


def _basket(lines: Any) -> Counter[tuple[Any, Decimal, Decimal]]:
    """The lines as a multiset of (product, qty, unit price); the order of the lines is not compared."""
    return Counter((line["product_id"], number(line["qty"]), number(line["unit_price"])) for line in lines)


def _source(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("quotation", payload["source_document_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``amount_twd`` of the order lines and ``deviates_from_quote`` (``None`` if the source cannot be read)."""
    amount = money(sum((number(l["qty"]) * number(l["unit_price"]) for l in payload["lines"]), Decimal(0)))
    source = _source(payload, erp)
    deviates: bool | None = None
    if source is not None:
        try:
            same_lines = _basket(payload["lines"]) == _basket(source.get("lines") or [])
            deviates = not same_lines or payload["payment_terms"] != source.get("payment_terms")
        except (InvalidOperation, KeyError, TypeError, ValueError):
            deviates = None
    return {"amount_twd": amount, "deviates_from_quote": deviates}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    source = _source(payload, erp)
    if source is None:
        valid, detail = False, "the source quotation does not exist"
    elif source.get("customer_id") != payload["customer_id"]:
        valid, detail = False, "the source quotation belongs to another customer"
    elif source.get("status") != "accepted":
        valid, detail = False, f"the source quotation status is {source.get('status')!r}, not accepted"
    else:
        valid, detail = True, ""
    open_orders = read(
        erp.search_documents("sales_order", {"source_document_id": payload["source_document_id"], "status": "open"}),
        "documents",
    )
    return [
        InvariantResult("source_document_valid", valid, detail),
        InvariantResult(
            "no_duplicate_order",
            not open_orders,
            "" if not open_orders else "an open sales order already references the source quotation",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("sales_order", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the sales order is not in the ERP")
    if document.get("credit_status") != "credit_hold":
        return VerificationResult(False, f"the credit status is {document.get('credit_status')!r}, not credit_hold")
    return VerificationResult(True)
