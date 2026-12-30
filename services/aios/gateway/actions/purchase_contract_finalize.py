"""Action ``purchase_contract.finalize``: the contract is the confirmed purchase order (XAIOS-249).

The payload names the order and states its terms (payment terms; material, quantity and unit price of every line;
no other field and no free text) so that the agent says what it intends. The gateway compares every one of them
with the ERP order; the ERP write takes only ``po_id`` and never the numbers of the payload.

Derived fact ``deviates_from_po``: the payment terms, materials, quantities or unit prices differ from the order
(``None`` when the order cannot be read).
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
        "po_id": _TEXT,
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
                            "material_id": _TEXT,
                            "qty": {"type": "number", "exclusiveMinimum": 0},
                            "unit_price": {"type": "number", "exclusiveMinimum": 0},
                        },
                        "required": ["material_id", "qty", "unit_price"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["payment_terms", "lines"],
            "additionalProperties": False,
        },
    },
    "required": ["po_id", "terms"],
    "additionalProperties": False,
}


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("purchase_order", payload["po_id"]), "document")


def _lines(lines: Any) -> list[tuple[str, Decimal, Decimal]]:
    return sorted((line["material_id"], number(line["qty"]), number(line["unit_price"])) for line in lines)


def _deviates(payload: Mapping[str, Any], order: Mapping[str, Any] | None) -> bool | None:
    if order is None:
        return None
    terms = payload["terms"]
    try:
        return terms["payment_terms"] != order["payment_terms"] or _lines(terms["lines"]) != _lines(order["lines"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    return {"deviates_from_po": _deviates(payload, _order(payload, erp))}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    order = _order(payload, erp)
    confirmed = order is not None and order["status"] == "confirmed"
    same = _deviates(payload, order) is False
    return [
        InvariantResult(
            "po_confirmed", confirmed, "" if confirmed else "the purchase order is not confirmed by the supplier"
        ),
        InvariantResult(
            "terms_match_po",
            same,
            "" if same else "the payment terms, materials, quantities or unit prices differ from the purchase order",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    contract = read(erp.get_document("purchase_contract", erp_refs.get("document_id")), "document")
    if contract is None:
        return VerificationResult(False, "the purchase contract is not in the ERP")
    if contract.get("po_id") != payload["po_id"] or contract.get("status") not in ("sent_for_signature", "signed"):
        # The supplier may sign between the write and the read-back (resume); a cancelled contract is no success.
        return VerificationResult(False, "the contract is not sent for signature or signed for the purchase order")
    return VerificationResult(True)
