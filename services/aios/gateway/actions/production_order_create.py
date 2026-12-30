"""Action ``production_order.create``: a production order for exactly the shortage of a sales order (XAIOS-248).

The shortage of a product is the ordered quantity minus the quantity reserved for this order minus the quantity in
``released`` or ``delivered`` shipments of the order, not below 0 (D68, not live ATP). The lines must equal the shortage product by product, every short product included. Derived facts
(``None`` when they cannot be read): ``shortage_qty``, the total shortage of the order, and ``estimated_cost_twd``,
the quantity of the lines times the standard cost of the products. The ERP write checks the shortage again.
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
        "due_date": _TEXT,
    },
    "required": ["order_id", "lines", "due_date"],
    "additionalProperties": False,
}


def _quantities(lines: Any) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for line in lines:
        totals[line["product_id"]] = totals.get(line["product_id"], Decimal(0)) + number(line["qty"])
    return totals


def _shortage(payload: Mapping[str, Any], erp: Any) -> dict[str, Decimal] | None:
    """The short products of the order and their shortage; ``None`` if the order, its shipments or a stock record
    cannot be read."""
    order = read(erp.get_document("sales_order", payload["order_id"]), "document")
    shipments = read(erp.search_documents("shipment", {"order_id": payload["order_id"]}, 100), "documents")
    if order is None or shipments is None:
        return None
    try:
        shipped = _quantities(
            line for shipment in shipments if shipment["status"] in ("released", "delivered") for line in shipment["lines"]
        )
        shortage: dict[str, Decimal] = {}
        for product_id, ordered in _quantities(order["lines"]).items():
            reservations = read(erp.get_stock(product_id), "reservations")
            if reservations is None:
                return None
            reserved = sum(
                (number(r["qty"]) for r in reservations if r["order_id"] == payload["order_id"]), Decimal(0)
            )
            covered = reserved + shipped.get(product_id, Decimal(0))
            if ordered > covered:
                shortage[product_id] = ordered - covered
        return shortage
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None


def _cost(lines: Any, erp: Any) -> Decimal | None:
    total = Decimal(0)
    for product_id, qty in _quantities(lines).items():
        product = read(erp.get_product(product_id), "product")
        if product is None:
            return None
        total += qty * number(product["std_cost_twd"])
    return money(total)


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    shortage = _shortage(payload, erp)
    return {
        "estimated_cost_twd": _cost(payload["lines"], erp),
        "shortage_qty": None if shortage is None else money(sum(shortage.values(), Decimal(0))),
    }


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    shortage = _shortage(payload, erp)
    wanted = _quantities(payload["lines"])
    equal = shortage == wanted
    open_orders = read(
        erp.search_documents("production_order", {"order_id": payload["order_id"], "status": "released"}, 100),
        "documents",
    )
    single = open_orders is not None and not any(
        wanted.keys() & _quantities(document["lines"]).keys() for document in open_orders
    )
    return [
        InvariantResult(
            "quantity_equals_shortage",
            equal,
            "" if equal else "the quantities differ from the shortage of the order (ordered minus reserved and shipped)",
        ),
        InvariantResult(
            "no_duplicate_production",
            single,
            "" if single else "a released production order exists for the same order and product",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("production_order", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the production order is not in the ERP")
    if document.get("order_id") != payload["order_id"] or document.get("status") != "released":
        return VerificationResult(False, "the production order is not released for the sales order")
    if _quantities(document["lines"]) != _quantities(payload["lines"]):
        return VerificationResult(False, "the lines of the production order differ from the requested lines")
    return VerificationResult(True)
