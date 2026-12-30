"""Action ``contract.finalize``: the contract of an accepted quotation is sent for signature (XAIOS-248).

The payload names the quotation and the customer and states the terms (payment terms; product, quantity and unit
price of every line; no other field and no free text) so that the agent says what it intends. The gateway compares
every one of them with the ERP quotation; the ERP write stores only the quotation id.

Derived fact ``deviates_from_quote``: the payment terms, products, quantities or unit prices differ from the
quotation (``None`` when the quotation cannot be read).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "quote_id": _TEXT,
        "customer_id": _TEXT,
        "terms": {
            "type": "object",
            "properties": {
                "payment_terms": _TEXT,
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
            "required": ["payment_terms", "lines"],
            "additionalProperties": False,
        },
    },
    "required": ["quote_id", "customer_id", "terms"],
    "additionalProperties": False,
}


def _quote(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("quotation", payload["quote_id"]), "document")


def _lines(lines: Any) -> list[tuple[str, Decimal, Decimal]]:
    return sorted((line["product_id"], number(line["qty"]), number(line["unit_price"])) for line in lines)


def _deviates(payload: Mapping[str, Any], quote: Mapping[str, Any] | None) -> bool | None:
    if quote is None:
        return None
    terms = payload["terms"]
    try:
        return terms["payment_terms"] != quote["payment_terms"] or _lines(terms["lines"]) != _lines(quote["lines"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    return {"deviates_from_quote": _deviates(payload, _quote(payload, erp))}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    quote = _quote(payload, erp)
    if quote is None:
        detail = "the quotation does not exist"
    elif quote.get("customer_id") != payload["customer_id"]:
        detail = "the quotation belongs to another customer"
    elif quote.get("status") != "accepted":
        detail = f"the quotation status is {quote.get('status')!r}, not accepted"
    else:
        detail = ""
    same = _deviates(payload, quote) is False
    return [
        InvariantResult("quote_accepted", detail == "", detail),
        InvariantResult(
            "terms_match_quote",
            same,
            "" if same else "the payment terms, products, quantities or unit prices differ from the quotation",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    contract = read(erp.get_document("contract", erp_refs.get("document_id")), "document")
    if contract is None:
        return VerificationResult(False, "the contract is not in the ERP")
    if contract.get("quote_id") != payload["quote_id"] or contract.get("status") not in ("sent_for_signature", "signed"):
        # The customer may sign between the write and the read-back (resume); a cancelled contract is no success.
        return VerificationResult(False, "the contract is not sent for signature or signed for the quotation")
    return VerificationResult(True)
