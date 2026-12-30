"""Action ``stock.reserve``: available and shortage quantity computed by the gateway (sufficient-stock case only).

Available quantity is ``on_hand - reserved`` of the product's inventory record. ``available_qty`` and
``shortage_qty`` are totals over the distinct products of the lines; an order that cannot be fully
reserved fails ``not_over_reserve`` (partial reservation is not implemented).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read, shipped_quantities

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
    },
    "required": ["order_id", "lines"],
    "additionalProperties": False,
}


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sales_order", payload["order_id"]), "document")


def _available(erp: Any, product_id: str, order_id: str) -> Decimal | None:
    """``on_hand - reserved`` without this order's own reservation (gateway.md section 6); ``None`` if unreadable."""
    stock = erp.get_stock(product_id)
    value = read(stock, "available")
    if value is None:
        return None
    own = sum((number(r["qty"]) for r in stock["reservations"] if r["order_id"] == order_id), Decimal(0))
    return number(value) + own


def _held(erp: Any, product_id: str, order_id: str) -> Decimal:
    """Quantity of the product already reserved for the order (D71)."""
    reservations = read(erp.get_stock(product_id), "reservations") or []
    return sum((number(r["qty"]) for r in reservations if r["order_id"] == order_id), Decimal(0))


def _wanted(lines: Any) -> dict[str, Decimal]:
    wanted: dict[str, Decimal] = {}
    for line in lines:
        wanted[line["product_id"]] = wanted.get(line["product_id"], Decimal(0)) + number(line["qty"])
    return wanted


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """Available and shortage quantity; ``None`` when the stock of a product cannot be read."""
    derived: dict[str, Any] = {"available_qty": None, "shortage_qty": None}
    try:
        available_total, shortage_total = Decimal(0), Decimal(0)
        for product_id, qty in _wanted(payload["lines"]).items():
            available = _available(erp, product_id, payload["order_id"])
            if available is None:
                return derived
            available_total += available
            shortage_total += max(qty - available, Decimal(0))
        return {"available_qty": money(available_total), "shortage_qty": money(shortage_total)}
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    order = _order(payload, erp)
    status = None if order is None else order.get("credit_status")
    released = InvariantResult(
        "order_released", status == "released",
        "" if status == "released" else f"the credit status of the order is {status!r}, not released",
    )
    shortage = derived.get("shortage_qty")
    ordered: dict[str, Decimal] = {}
    try:
        if order is not None:
            for line in order["lines"]:
                ordered[line["product_id"]] = ordered.get(line["product_id"], Decimal(0)) + number(line["qty"])
        wanted = _wanted(payload["lines"])
        shipped = shipped_quantities(erp, payload["order_id"])
        held = {p: _held(erp, p, payload["order_id"]) for p in wanted}
    except (InvalidOperation, KeyError, TypeError, ValueError):
        wanted, shipped, held = {}, None, {}
    if shortage is None or order is None or not wanted or shipped is None:
        detail = "the stock or the order cannot be determined"
    elif shortage > 0:
        detail = f"the available stock is short by {shortage}"
    else:
        over = [
            p for p, q in wanted.items()
            if held[p] + q + shipped.get(p, Decimal(0)) > ordered.get(p, Decimal(0))
        ]
        detail = (
            f"reserved quantity of {', '.join(over)} plus the quantity already reserved or shipped exceeds the ordered quantity"
            if over else ""
        )
    return [released, InvariantResult("not_over_reserve", detail == "", detail)]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    order_id = erp_refs.get("document_id")
    for product_id, qty in _wanted(payload["lines"]).items():
        stock = erp.get_stock(product_id)
        if "error" in stock:
            return VerificationResult(False, f"the stock of {product_id} cannot be read back")
        reserved = sum((number(r["qty"]) for r in stock["reservations"] if r["order_id"] == order_id), Decimal(0))
        if reserved != qty:
            return VerificationResult(False, f"{product_id}: reserved {reserved} for the order, expected {qty}")
    return VerificationResult(True)
