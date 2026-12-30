"""The one ERP-side definition of "shipped" (D68, D71): lines of the order's ``released`` or ``delivered`` shipments,
and the quantities the D71 bound (reserved plus shipped must not exceed ordered) is computed from.

Imported by ``writes``, ``customer_input`` and ``read_tools`` (this module imports none of them). The gateway side has
its own single definition, ``aios.gateway.actions._common.shipped_quantities``.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

__all__ = ["order_bound", "quantities", "reserved_for_order", "shipped_by_product"]


def quantities(lines: list[dict[str, Any]]) -> dict[str, Decimal]:
    """The quantity of every product over all lines."""
    totals: dict[str, Decimal] = {}
    for line in lines:
        totals[line["product_id"]] = totals.get(line["product_id"], Decimal(0)) + Decimal(str(line["qty"]))
    return totals


def reserved_for_order(connection: sqlite3.Connection, order_id: str, product_id: str) -> Decimal:
    """Quantity of the product currently reserved for the order."""
    rows = connection.execute(
        "SELECT qty FROM main.reservations WHERE order_id = ? AND product_id = ?", (order_id, product_id)
    ).fetchall()
    return sum((Decimal(str(qty)) for (qty,) in rows), Decimal(0))


def order_bound(connection: sqlite3.Connection, order_id: str, product_id: str) -> tuple[Decimal, Decimal]:
    """Ordered quantity of the product and quantity already shipped (released or delivered shipments), D71."""
    lines = connection.execute("SELECT lines FROM main.sales_orders WHERE id = ?", (order_id,)).fetchone()[0]
    ordered = quantities(json.loads(lines)).get(product_id, Decimal(0))
    return ordered, shipped_by_product(connection, order_id).get(product_id, Decimal(0))


def shipped_by_product(connection: sqlite3.Connection, order_id: str) -> dict[str, Decimal]:
    """Quantity per product in the order's ``released`` or ``delivered`` shipments (exact Decimal sums)."""
    shipped: dict[str, Decimal] = {}
    for (lines,) in connection.execute(
        "SELECT lines FROM main.shipments WHERE order_id = ? AND status IN ('released', 'delivered')", (order_id,)
    ).fetchall():
        for line in json.loads(lines):
            shipped[line["product_id"]] = shipped.get(line["product_id"], Decimal(0)) + Decimal(str(line["qty"]))
    return shipped
