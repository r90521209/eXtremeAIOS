"""Action ``shipment.release``: stock reserved, ship-to equal to the customer master address, no partial shipment.

``credit_status`` and ``reserved_qty`` are read from the ERP by the gateway (never taken from the agent):
a released order is ``clear``, any other status is passed on as it is. ``reserved_qty`` is the total
reserved for this order over the products of the lines. The ship-to must equal the registered address
of the customer master after trimming blanks (exact comparison, no fuzzy match; a missing address
fails closed).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read, shipped_quantities, unwrap

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "order_id": _TEXT,
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {"product_id": _TEXT, "qty": {"type": "number", "exclusiveMinimum": 0}},
                "required": ["product_id", "qty"],
                "additionalProperties": False,
            },
        },
        "partial": {"type": "boolean"},
        "ship_to": _TEXT,
    },
    "required": ["order_id", "lines", "partial", "ship_to"],
    "additionalProperties": False,
}


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sales_order", payload["order_id"]), "document")


def _wanted(lines: Any) -> dict[str, Decimal]:
    wanted: dict[str, Decimal] = {}
    for line in lines:
        wanted[line["product_id"]] = wanted.get(line["product_id"], Decimal(0)) + number(line["qty"])
    return wanted


def _reserved(erp: Any, order_id: str, product_id: str) -> Decimal | None:
    """Quantity of ``product_id`` reserved for the order; ``None`` when the product has no stock record."""
    reservations = read(erp.get_stock(product_id), "reservations")
    if reservations is None:
        return None
    return sum((number(r["qty"]) for r in reservations if r["order_id"] == order_id), Decimal(0))


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``credit_status`` (clear or the raw status) and ``reserved_qty``; ``None`` when unreadable."""
    derived: dict[str, Any] = {"credit_status": None, "reserved_qty": None}
    order = _order(payload, erp)
    if order is None:
        return derived
    status = order.get("credit_status")
    derived["credit_status"] = "clear" if status == "released" else status
    try:
        total = Decimal(0)
        for product_id in _wanted(payload["lines"]):
            reserved = _reserved(erp, payload["order_id"], product_id)
            if reserved is None:
                return derived
            total += reserved
        derived["reserved_qty"] = total
    except (InvalidOperation, KeyError, TypeError, ValueError):
        derived["reserved_qty"] = None
    return derived


def _stock_reserved(payload: Mapping[str, Any], erp: Any) -> InvariantResult:
    try:
        short = []
        shipped = shipped_quantities(erp, payload["order_id"])
        order = _order(payload, erp)
        if shipped is None or order is None:
            return InvariantResult("stock_reserved", False, "the shipped quantity of the order cannot be determined")
        ordered = _wanted(order["lines"])
        for product_id, qty in _wanted(payload["lines"]).items():
            reserved = _reserved(erp, payload["order_id"], product_id)
            if reserved is None:
                return InvariantResult("stock_reserved", False, "the reservation of the order cannot be determined")
            if qty > reserved:
                short.append(f"{product_id}: shipping {qty}, reserved {reserved}")
            elif shipped.get(product_id, Decimal(0)) + qty > ordered.get(product_id, Decimal(0)):
                short.append(
                    f"{product_id}: shipping {qty}, already shipped {shipped.get(product_id, Decimal(0))}, "
                    f"ordered {ordered.get(product_id, Decimal(0))}"
                )
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return InvariantResult("stock_reserved", False, "the shipped quantities cannot be determined")
    if short:
        return InvariantResult(
            "stock_reserved", False, "shipped quantity exceeds the reserved or the ordered quantity (" + "; ".join(short) + ")"
        )
    return InvariantResult("stock_reserved", True)


def _ship_to(payload: Mapping[str, Any], erp: Any) -> InvariantResult:
    order = _order(payload, erp)
    customer = None if order is None else read(erp.get_customer(order["customer_id"]), "customer")
    address = None if customer is None else unwrap(customer.get("registered_address"))
    if not isinstance(address, str) or not address.strip():
        return InvariantResult(
            "ship_to_is_customer_address", False, "the customer master has no registered address to compare with"
        )
    shipped = payload["ship_to"]
    ok = isinstance(shipped, str) and shipped.strip() == address.strip()
    return InvariantResult(
        "ship_to_is_customer_address", ok, "" if ok else "ship_to is not the registered address of the customer"
    )


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    allowed = rules.get("fulfillment", {}).get("partial_shipment_allowed") is True
    partial_ok = allowed or payload.get("partial") is not True
    return [
        _stock_reserved(payload, erp),
        _ship_to(payload, erp),
        InvariantResult(
            "partial_policy",
            partial_ok,
            "" if partial_ok else "partial shipment is not allowed by the tenant (partial_shipment_allowed is false)",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    shipment = read(erp.get_document("shipment", erp_refs.get("document_id")), "document")
    if shipment is None:
        return VerificationResult(False, "the shipment cannot be read back from the ERP")
    if shipment.get("status") != "released":
        return VerificationResult(False, f"the shipment status is {shipment.get('status')!r}, not released")
    if shipment.get("order_id") != payload["order_id"]:
        return VerificationResult(False, "the shipment belongs to another order")
    try:
        if _wanted(shipment["lines"]) != _wanted(payload["lines"]):
            return VerificationResult(False, "the shipped lines differ from the requested lines")
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the shipped lines cannot be read back")
    return VerificationResult(True)
