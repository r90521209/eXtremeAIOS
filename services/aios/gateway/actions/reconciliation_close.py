"""Action ``reconciliation.close``: close the reconciliation of one order (only the no-difference case is tested).

``open_difference_twd`` is computed by the gateway from the ERP, never taken from the agent: the sum of the
absolute gaps between the four documents of the order, all in TWD including VAT: ordered (order lines at the
order price) against shipped (shipment lines), shipped against invoiced (invoice totals), and invoiced
against paid (payment applications). Any amount that cannot be computed gives ``None`` (the invariant then
fails and the approval policy, which needs a number, is never reached).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions.invoice_issue import _subtotal

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"order_id": {"type": "string", "minLength": 1}},
    "required": ["order_id"],
    "additionalProperties": False,
}


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sales_order", payload["order_id"]), "document")


def _documents(kind: str, payload: Mapping[str, Any], erp: Any) -> list[Mapping[str, Any]]:
    return read(erp.search_documents(kind, {"order_id": payload["order_id"]}), "documents") or []  # type: ignore[no-any-return]


def _applications(invoices: list[Mapping[str, Any]], erp: Any) -> list[Mapping[str, Any]]:
    found: list[Mapping[str, Any]] = []
    for invoice in invoices:
        found.extend(read(erp.get_payment_applications(invoice["id"]), "applications"))
    return found


def _gross(subtotal: Decimal, rules: Mapping[str, Any]) -> Decimal:
    """Subtotal plus VAT, rounded as invoice.issue rounds it."""
    rate = number(rules["invoicing"]["vat_rate_pct"])
    return money(subtotal) + money(subtotal * rate / 100)


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``open_difference_twd``; ``None`` when the order chain cannot be read or an amount cannot be computed."""
    derived: dict[str, Any] = {"open_difference_twd": None}
    order = _order(payload, erp)
    if order is None:
        return derived
    shipments, invoices = _documents("shipment", payload, erp), _documents("invoice", payload, erp)
    try:
        ordered = _gross(sum((number(line["qty"]) * number(line["unit_price"]) for line in order["lines"]), Decimal(0)), rules)
        shipped = Decimal(0)
        for shipment in shipments:
            subtotal = _subtotal(shipment, order)
            if subtotal is None:
                return derived
            shipped += _gross(subtotal, rules)
        invoiced = sum((number(i["total_twd"]) for i in invoices), Decimal(0))
        paid = sum((number(a["amount_twd"]) for a in _applications(invoices, erp)), Decimal(0))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return derived
    gap = abs(ordered - shipped) + abs(shipped - invoiced) + abs(invoiced - paid)
    derived["open_difference_twd"] = money(gap)
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    """chain_complete: the order, a shipment, an invoice and a payment application all exist."""
    if _order(payload, erp) is None:
        return [InvariantResult("chain_complete", False, "the order does not exist")]
    invoices = _documents("invoice", payload, erp)
    missing = [
        name
        for name, found in (
            ("shipment", _documents("shipment", payload, erp)),
            ("invoice", invoices),
            ("payment", _applications(invoices, erp)),
        )
        if not found
    ]
    if missing:
        return [InvariantResult("chain_complete", False, "no " + ", no ".join(missing) + " for the order")]
    if derived.get("open_difference_twd") is None:
        return [InvariantResult("chain_complete", False, "the difference cannot be computed from the ERP")]
    return [InvariantResult("chain_complete", True)]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    record = read(erp.get_document("reconciliation", erp_refs.get("document_id")), "document")
    if record is None:
        return VerificationResult(False, "the reconciliation cannot be read back from the ERP")
    if record.get("order_id") != payload["order_id"] or record.get("status") != "closed":
        return VerificationResult(False, "the reconciliation belongs to another order or is not closed")
    try:
        if money(number(record["difference_twd"])) != money(number(derived["open_difference_twd"])):
            return VerificationResult(False, "the reconciliation difference differs from the computed one")
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the reconciliation difference cannot be compared")
    return VerificationResult(True)
