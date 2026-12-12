"""Action ``invoice.issue``: invoice the lines of one released shipment at the order price plus tenant VAT.

The payload names only the order and the shipment; the amounts are derived by the gateway from the ERP
(shipped quantity x unit price of the order, ``vat_rate_pct`` of the tenant) and are never taken from the
agent. ``amount_twd`` is the invoice total including VAT, ``subtotal_twd`` the amount excluding VAT.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"order_id": _TEXT, "shipment_id": _TEXT},
    "required": ["order_id", "shipment_id"],
    "additionalProperties": False,
}

_NET_DAYS = {"net30": 30, "net60": 60, "prepaid": 0}


def _due_date(terms: Any, today: date) -> date | None:
    """Due date of an invoice issued on ``today`` (owner decision of XAIOS-153, answer A).

    ``eom30`` is the last day of the invoice month plus 30 days (2026-12-12 -> 2027-01-30);
    ``net30`` and ``net60`` are the invoice date plus 30 and 60 days; ``prepaid`` is due on the
    invoice date. Any other terms are unknown and give ``None`` (the invariant then fails).
    """
    if terms == "eom30":
        last = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
        return last + timedelta(days=30)
    if terms in _NET_DAYS:
        return today + timedelta(days=_NET_DAYS[terms])
    return None


def _shipment(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("shipment", payload["shipment_id"]), "document")


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sales_order", payload["order_id"]), "document")


def _subtotal(shipment: Mapping[str, Any], order: Mapping[str, Any]) -> Decimal | None:
    """Sum of shipped quantity x order unit price; ``None`` when a price is missing or ambiguous."""
    prices: dict[str, set[Decimal]] = {}
    for line in order["lines"]:
        prices.setdefault(line["product_id"], set()).add(number(line["unit_price"]))
    total = Decimal(0)
    for line in shipment["lines"]:
        found = prices.get(line["product_id"], set())
        if len(found) != 1:
            return None
        total += number(line["qty"]) * next(iter(found))
    return total


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """Amounts and due date; a field is ``None`` when it cannot be computed (the invariants then fail)."""
    derived: dict[str, Any] = {"subtotal_twd": None, "amount_twd": None, "tax_twd": None, "due_date": None}
    shipment, order = _shipment(payload, erp), _order(payload, erp)
    if shipment is None or order is None:
        return derived
    try:
        subtotal = _subtotal(shipment, order)
        rate = number(rules["invoicing"]["vat_rate_pct"])
        if subtotal is not None:
            tax = money(subtotal * rate / 100)
            derived.update(subtotal_twd=money(subtotal), tax_twd=tax, amount_twd=money(subtotal) + tax)
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    due = _due_date(order.get("payment_terms"), erp.today())
    derived["due_date"] = None if due is None else due.isoformat()
    return derived


def _shipment_released(payload: Mapping[str, Any], erp: Any) -> InvariantResult:
    shipment = _shipment(payload, erp)
    if shipment is None:
        return InvariantResult("shipment_released", False, "the shipment does not exist")
    if shipment.get("order_id") != payload["order_id"]:
        return InvariantResult("shipment_released", False, "the shipment belongs to another order")
    if shipment.get("status") not in ("released", "delivered"):
        return InvariantResult("shipment_released", False, f"the shipment status is {shipment.get('status')!r}")
    invoiced = read(erp.search_documents("invoice", {"shipment_id": payload["shipment_id"]}), "documents")
    if invoiced is None or invoiced:
        return InvariantResult("shipment_released", False, "the shipment is invoiced already")
    return InvariantResult("shipment_released", True)


def _amounts_computed(derived: Mapping[str, Any]) -> InvariantResult:
    missing = [k for k in ("subtotal_twd", "tax_twd", "amount_twd", "due_date") if derived.get(k) is None]
    if missing:
        return InvariantResult(
            "amounts_computed_by_gateway", False, "cannot be computed from the ERP: " + ", ".join(missing)
        )
    return InvariantResult("amounts_computed_by_gateway", True)


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    return [_shipment_released(payload, erp), _amounts_computed(derived)]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    invoice = read(erp.get_document("invoice", erp_refs.get("document_id")), "document")
    if invoice is None:
        return VerificationResult(False, "the invoice cannot be read back from the ERP")
    if invoice.get("order_id") != payload["order_id"] or invoice.get("shipment_id") != payload["shipment_id"]:
        return VerificationResult(False, "the invoice belongs to another order or shipment")
    try:
        total = money(number(derived["amount_twd"]))
        if money(number(invoice["total_twd"])) != total:
            return VerificationResult(False, "the invoice total differs from the computed amount")
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the invoice total cannot be compared")
    items = read(erp.get_ar_items(invoice_id=invoice["id"]), "items")
    if not items:
        return VerificationResult(False, "the invoice has no AR item")
    if [money(number(i["original_twd"])) for i in items] != [total]:
        return VerificationResult(False, "the AR item amount differs from the invoice total")
    return VerificationResult(True)
