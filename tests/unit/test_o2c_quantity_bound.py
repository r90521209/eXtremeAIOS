"""XAIOS-289 (D71): reservation and shipment of an O2C order cannot exceed the ordered quantity.

One test per acceptance criterion (D45): the ERP and the gateway simulation are checked side by side.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_common, read_tools, writes
from aios.common import context
from aios.gateway.actions import (
    _common,
    production_order_create,
    shipment_release,
    stock_reserve,
)
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
PRODUCT = "P-CN-0401"
CASE = "CASE-A"
ORDERED = [{"product_id": PRODUCT, "qty": 10, "unit_price": 12.0}]


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[writes.MockErpWriter]:
    root = tmp_path / "repo"
    shutil.copytree(REPO / TENANT_DIR, root / TENANT_DIR)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield writes.MockErpWriter()
    context._reset_for_tests()


def _rows(statement: str) -> list[Any]:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(statement).fetchall()


class _Order:
    """An open, released order of 10 pieces, with write and gateway-simulation helpers."""

    def __init__(self, writer: writes.MockErpWriter, ordered: list[dict[str, Any]] = ORDERED) -> None:
        self.writer, self.count = writer, 0
        quote = self.write("create_quotation", customer_id="C-1001", lines=ordered, payment_terms="eom30",
                           valid_until="2026-12-31")
        with closing(db.connect_readwrite()) as connection, connection:
            connection.execute("UPDATE quotations SET status = 'accepted' WHERE id = ?", (quote,))
        self.id = self.write("create_sales_order", customer_id="C-1001", source_document_id=quote, lines=ordered,
                             payment_terms="eom30")
        self.write("set_order_credit_status", order_id=self.id, credit_status="released")

    def write(self, operation: str, **arguments: Any) -> str:
        self.count += 1
        return getattr(self.writer, operation)(f"k-{self.count}", case_id=CASE, **arguments)["document_id"]

    @staticmethod
    def lines(qty: int) -> list[dict[str, Any]]:
        return [{"product_id": PRODUCT, "qty": qty}]

    def reserve(self, qty: int) -> None:
        self.write("reserve_stock", order_id=self.id, lines=self.lines(qty))

    def ship(self, qty: int) -> None:
        self.write("release_shipment", order_id=self.id, lines=self.lines(qty), ship_to="Taipei")

    def reserve_failed(self, qty: int) -> list[str]:
        payload = {"order_id": self.id, "lines": self.lines(qty)}
        derived = stock_reserve.derive(payload, read_tools, {})
        return [r.id for r in stock_reserve.check_invariants(payload, derived, read_tools, {}) if not r.passed]

    def ship_failed(self, qty: int) -> list[str]:
        payload = {"order_id": self.id, "lines": self.lines(qty), "partial": False, "ship_to": "Taipei"}
        derived = shipment_release.derive(payload, read_tools, {})
        results = shipment_release.check_invariants(
            payload, derived, read_tools, {"fulfillment": {"partial_shipment_allowed": True}})
        return [r.id for r in results if r.id == "stock_reserved" and not r.passed]


def test_ac1_a_fully_shipped_order_cannot_be_reserved_again(erp: writes.MockErpWriter) -> None:
    order = _Order(erp)
    order.reserve(10)
    order.ship(10)
    before = (_rows("SELECT * FROM reservations"), _rows("SELECT * FROM inventory"))
    with pytest.raises(writes.IntegrityRejected) as refused:
        order.reserve(10)
    assert refused.value.check == "inventory"
    assert (_rows("SELECT * FROM reservations"), _rows("SELECT * FROM inventory")) == before
    assert order.reserve_failed(10) == ["not_over_reserve"]


def test_ac2_a_partly_shipped_order_is_bounded_by_the_remaining_quantity(erp: writes.MockErpWriter) -> None:
    order = _Order(erp)
    order.reserve(6)
    order.ship(6)
    with pytest.raises(writes.IntegrityRejected) as refused:
        order.reserve(5)
    assert refused.value.check == "inventory"
    assert order.reserve_failed(5) == ["not_over_reserve"]
    assert order.reserve_failed(4) == []
    order.reserve(4)
    # Legacy data: 9 reserved although 6 are shipped, so only the ordered bound can refuse the shipment of 5.
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE reservations SET qty = 9 WHERE order_id = ?", (order.id,))
        connection.execute("UPDATE inventory SET reserved = reserved + 5 WHERE product_id = ?", (PRODUCT,))
    with pytest.raises(writes.IntegrityRejected) as too_much:
        order.ship(5)
    assert too_much.value.check == "inventory"
    assert order.ship_failed(5) == ["stock_reserved"]
    assert order.ship_failed(4) == []
    order.ship(4)


def _failed(module: Any, payload: dict[str, Any]) -> list[str]:
    derived = module.derive(payload, read_tools, {})
    results = module.check_invariants(payload, derived, read_tools, {"fulfillment": {"partial_shipment_allowed": True}})
    return [r.id for r in results if not r.passed]


def test_xaios_302_ac1_a_shipment_read_at_the_limit_is_not_trusted(erp: writes.MockErpWriter) -> None:
    assert _common.SHIPMENT_READ_LIMIT == read_common.MAX_LIMIT
    order = _Order(erp)
    order.reserve(1)
    payload = {"order_id": order.id, "lines": order.lines(1)}
    release = {**payload, "partial": False, "ship_to": "Taipei"}
    production = {"order_id": order.id, "lines": order.lines(9)}  # ordered 10 minus reserved 1
    # Baseline: with no shipments all three invariants pass, so the failures below come from the read limit alone.
    assert _failed(stock_reserve, payload) == []
    assert "stock_reserved" not in _failed(shipment_release, release)
    assert _failed(production_order_create, production) == []
    with closing(db.connect_readwrite()) as connection, connection:
        connection.executemany(
            "INSERT INTO shipments (id, order_id, case_id, lines, ship_to, status, released_at) "
            "VALUES (?, ?, ?, '[]', 'Taipei', 'released', '2026-12-01')",
            [(f"SH-{n:03d}", order.id, CASE) for n in range(100)],
        )
    assert _failed(stock_reserve, payload) == ["not_over_reserve"]
    assert "stock_reserved" in _failed(shipment_release, release)
    assert _failed(production_order_create, production) == ["quantity_equals_shortage"]


def test_xaios_302_ac2_one_shipped_definition_keeps_shortage_and_bounds(erp: writes.MockErpWriter) -> None:
    other = "P-CN-0802"
    order = _Order(erp, [*ORDERED, {"product_id": other, "qty": 6, "unit_price": 6.5}])
    both = lambda a, b: [{"product_id": PRODUCT, "qty": a}, {"product_id": other, "qty": b}]
    order.write("reserve_stock", order_id=order.id, lines=both(5, 3))
    order.write("release_shipment", order_id=order.id, lines=both(3, 1), ship_to="Taipei")
    delivered = order.write("release_shipment", order_id=order.id, lines=both(2, 1), ship_to="Taipei")
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE shipments SET status = 'delivered' WHERE id = ?", (delivered,))
    # Shipped 5 and 2 (released plus delivered); reservations are consumed: shortage 5 and 3, bound 5 and 4.
    assert read_tools.get_document("sales_order", order.id)["document"]["shortage_qty"] == 8
    payload = {"order_id": order.id, "lines": both(5, 3)}
    assert production_order_create.derive(payload, read_tools, {})["shortage_qty"] == 8
    assert _failed(production_order_create, payload) == []
    assert _failed(production_order_create, {**payload, "lines": both(6, 3)}) == ["quantity_equals_shortage"]
    assert order.reserve_failed(6) == ["not_over_reserve"]
    assert order.reserve_failed(5) == []
    with pytest.raises(writes.IntegrityRejected):
        order.write("reserve_stock", order_id=order.id, lines=order.lines(6))
    with pytest.raises(writes.IntegrityRejected):
        order.write("create_production_order", order_id=order.id, lines=both(6, 3), due_date="2027-01-15")
    order.write("create_production_order", order_id=order.id, lines=both(5, 3), due_date="2027-01-15")
    # release_shipment: 5 of the product are shipped and 10 ordered; reservation raised (legacy) so only the bound refuses 6.
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("DELETE FROM reservations WHERE order_id = ? AND product_id = ?", (order.id, PRODUCT))
        connection.execute("INSERT INTO reservations (id, case_id, order_id, product_id, qty) VALUES ('RSV-LEGACY', ?, ?, ?, 9)",
                           (CASE, order.id, PRODUCT))
        connection.execute("UPDATE inventory SET reserved = reserved + 4 WHERE product_id = ?", (PRODUCT,))
    with pytest.raises(writes.IntegrityRejected):
        order.ship(6)
    assert order.ship_failed(6) == ["stock_reserved"]
    assert order.ship_failed(5) == []
    order.ship(5)
