"""The one ERP-side definition of "shipped" (D68, D71): lines of the order's ``released`` or ``delivered`` shipments.

Imported by ``writes`` and ``read_tools`` (this module imports neither). The gateway side has its own single
definition, ``aios.gateway.actions._common.shipped_quantities``.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

__all__ = ["shipped_by_product"]


def shipped_by_product(connection: sqlite3.Connection, order_id: str) -> dict[str, Decimal]:
    """Quantity per product in the order's ``released`` or ``delivered`` shipments (exact Decimal sums)."""
    shipped: dict[str, Decimal] = {}
    for (lines,) in connection.execute(
        "SELECT lines FROM main.shipments WHERE order_id = ? AND status IN ('released', 'delivered')", (order_id,)
    ).fetchall():
        for line in json.loads(lines):
            shipped[line["product_id"]] = shipped.get(line["product_id"], Decimal(0)) + Decimal(str(line["qty"]))
    return shipped
