"""Action ``sales_order.create``: deviation from the source quotation, computed by the gateway.

The source is an accepted quotation or a signed contract (XAIOS-267); a contract is compared through its quotation.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
_PAGE = 100  # the largest page the ERP search returns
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


def _source(payload: Mapping[str, Any], erp: Any) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """``(contract, quotation)`` of the source document.

    The source is a quotation (``contract`` is ``None``) or a contract, which stands for the quotation it names.
    A part that does not exist is ``None``.
    """
    source_id = payload["source_document_id"]
    quote = read(erp.get_document("quotation", source_id), "document")
    if quote is not None:
        return None, quote
    contract = read(erp.get_document("contract", source_id), "document")
    if contract is None:
        return None, None
    return contract, read(erp.get_document("quotation", contract.get("quote_id")), "document")


def _has_open_order(source_id: str, quote_id: str | None, erp: Any) -> bool:
    """True if an open order references the source, its quotation or any contract of that quotation.

    A contract list that fills the page may be cut off, so it counts as a duplicate (fail closed).
    """
    ids = {source_id}
    if quote_id is not None:
        contracts = read(erp.search_documents("contract", {"quote_id": quote_id}, _PAGE), "documents")
        if len(contracts) >= _PAGE:
            return True
        ids |= {quote_id, *(contract["id"] for contract in contracts)}
    return any(
        read(erp.search_documents("sales_order", {"source_document_id": one, "status": "open"}), "documents")
        for one in sorted(ids)
    )


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``amount_twd`` of the order lines and ``deviates_from_quote`` (``None`` if the source cannot be read)."""
    amount = money(sum((number(l["qty"]) * number(l["unit_price"]) for l in payload["lines"]), Decimal(0)))
    _, quote = _source(payload, erp)
    deviates: bool | None = None
    if quote is not None:
        try:
            same_lines = _basket(payload["lines"]) == _basket(quote.get("lines") or [])
            deviates = not same_lines or payload["payment_terms"] != quote.get("payment_terms")
        except (InvalidOperation, KeyError, TypeError, ValueError):
            deviates = None
    return {"amount_twd": amount, "deviates_from_quote": deviates}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    contract, quote = _source(payload, erp)
    if contract is not None and contract.get("status") != "signed":
        valid, detail = False, f"the source contract status is {contract.get('status')!r}, not signed"
    elif quote is None:
        valid, detail = False, "the source quotation or contract does not exist"
    elif quote.get("customer_id") != payload["customer_id"]:
        valid, detail = False, "the source quotation belongs to another customer"
    elif quote.get("status") != "accepted":
        valid, detail = False, f"the source quotation status is {quote.get('status')!r}, not accepted"
    else:
        valid, detail = True, ""
    quote_id = quote["id"] if quote is not None else (contract or {}).get("quote_id")
    duplicate = _has_open_order(payload["source_document_id"], quote_id, erp)
    return [
        InvariantResult("source_document_valid", valid, detail),
        InvariantResult(
            "no_duplicate_order",
            not duplicate,
            "" if not duplicate else "an open sales order already references the source quotation or its contract",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("sales_order", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the sales order is not in the ERP")
    if document.get("credit_status") != "credit_hold":
        return VerificationResult(False, f"the credit status is {document.get('credit_status')!r}, not credit_hold")
    return VerificationResult(True)
