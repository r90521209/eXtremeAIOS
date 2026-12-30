"""XAIOS-281 (D68): O2C ERP writes refuse documents of another case; the shortage of an order deducts shipments.

One test per acceptance criterion (D45); the gateway scenario is in tests/integration.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_tools, writes
from aios.common import context
from aios.gateway.actions import production_order_create
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
PRODUCT = "P-CN-0401"
LINES = [{"product_id": PRODUCT, "qty": 10, "unit_price": 12.0}]
OWNER, OTHER = "CASE-A", "CASE-B"
CUSTOMER = "C-1001"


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


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _sql(statement: str, *values: Any) -> None:
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute(statement, values)


class _Case:
    """Builds documents of the owning case; every call takes a fresh idempotency key."""

    def __init__(self, writer: writes.MockErpWriter) -> None:
        self.writer = writer
        self.count = 0

    def write(self, operation: str, **arguments: Any) -> str:
        self.count += 1
        return getattr(self.writer, operation)(f"a-{self.count}", case_id=OWNER, **arguments)["document_id"]

    def quote(self) -> str:
        quote_id = self.write("create_quotation", customer_id=CUSTOMER, lines=LINES, payment_terms="eom30",
                              valid_until="2026-12-31")
        _sql("UPDATE quotations SET status = 'accepted' WHERE id = ?", quote_id)
        return quote_id

    def order(self, *, released: bool = True) -> str:
        order_id = self.write("create_sales_order", customer_id=CUSTOMER, source_document_id=self.quote(),
                              lines=LINES, payment_terms="eom30")
        if released:
            self.write("set_order_credit_status", order_id=order_id, credit_status="released")
        return order_id

    def reserved_order(self) -> str:
        order_id = self.order()
        self.write("reserve_stock", order_id=order_id, lines=LINES)
        return order_id

    def shipment(self) -> tuple[str, str]:
        order_id = self.reserved_order()
        return order_id, self.write("release_shipment", order_id=order_id, lines=LINES, ship_to="Taipei")

    def invoice(self) -> str:
        order_id, shipment_id = self.shipment()
        return self.write("issue_invoice", order_id=order_id, shipment_id=shipment_id, subtotal_twd=Decimal(120),
                          tax_twd=Decimal(6), total_twd=Decimal(126), due_date="2027-01-31")


def test_ac1_o2c_writes_refuse_documents_of_another_case(erp: writes.MockErpWriter) -> None:
    owner = _Case(erp)
    contract_quote = owner.quote()
    signed = owner.write("create_contract", quote_id=owner.quote(), customer_id=CUSTOMER)
    _sql("UPDATE contracts SET status = 'signed' WHERE id = ?", signed)
    held, released, reserved = owner.order(released=False), owner.order(), owner.reserved_order()
    shipped_order, shipment_id = owner.shipment()
    invoice_id = owner.invoice()
    _sql("INSERT INTO bank_receipts (id, payer, amount_twd, reference, unapplied_twd, received_at) "
         "VALUES ('BR-1', 'payer', 126, 'ref', 126, '2026-12-01T00:00:00Z')")
    order_terms = {"customer_id": CUSTOMER, "lines": LINES, "payment_terms": "eom30"}
    attempts: list[tuple[str, dict[str, Any]]] = [
        ("create_contract", {"quote_id": contract_quote, "customer_id": CUSTOMER}),
        ("create_sales_order", {**order_terms, "source_document_id": owner.quote()}),
        ("create_sales_order", {**order_terms, "source_document_id": signed}),
        ("set_order_credit_status", {"order_id": held, "credit_status": "released"}),
        ("reserve_stock", {"order_id": released, "lines": LINES}),
        ("release_shipment", {"order_id": reserved, "lines": LINES, "ship_to": "Taipei"}),
        ("issue_invoice", {"order_id": shipped_order, "shipment_id": shipment_id, "subtotal_twd": Decimal(120),
                           "tax_twd": Decimal(6), "total_twd": Decimal(126), "due_date": "2027-01-31"}),
        ("apply_payment", {"receipt_id": "BR-1", "invoice_id": invoice_id, "amount_twd": 126}),
        ("close_reconciliation", {"order_id": released, "difference_twd": 0}),
        ("post_revenue_journal", {"invoice_id": invoice_id, "period": "2026-12", "amount_twd": 120}),
        ("create_production_order", {"order_id": released, "lines": [{"product_id": PRODUCT, "qty": 10}],
                                     "due_date": "2027-01-15"}),
    ]
    before = _dump()

    for number, (operation, arguments) in enumerate(attempts):
        with pytest.raises(writes.IntegrityRejected, match="belongs to another case") as refused:
            getattr(erp, operation)(f"b-{number}", case_id=OTHER, **arguments)
        assert refused.value.check == "reference", operation
        assert _dump() == before, operation


def test_ac3_a_shipped_order_has_no_shortage(erp: writes.MockErpWriter) -> None:
    owner = _Case(erp)
    shipped_order, _ = owner.shipment()
    open_order = owner.order()
    lines = [{"product_id": PRODUCT, "qty": 10}]

    def shortage(order_id: str) -> tuple[Any, Any]:
        """The read tool's and the gateway action's figure."""
        document = read_tools.get_document("sales_order", order_id)["document"]
        derived = production_order_create.derive({"order_id": order_id, "lines": lines}, read_tools, {})
        return document["shortage_qty"], derived["shortage_qty"]

    def produce(order_id: str) -> None:
        erp.create_production_order(f"p-{order_id}", case_id=OWNER, order_id=order_id, lines=lines,
                                    due_date="2027-01-15", preview=True)

    assert shortage(shipped_order) == (0, 0)
    with pytest.raises(writes.IntegrityRejected, match="do not equal the shortage"):
        produce(shipped_order)
    assert shortage(open_order) == (10, 10)
    produce(open_order)
    _sql("INSERT INTO reservations (id, case_id, order_id, product_id, qty) VALUES ('RS-1', ?, ?, ?, 3)",
         OWNER, shipped_order, PRODUCT)
    assert shortage(shipped_order) == (0, 0)  # covered twice: never below 0
    # XAIOS-291: a delivered shipment (confirm_receipt) still counts as shipped, with nothing reserved
    _sql("DELETE FROM reservations WHERE order_id = ?", shipped_order)
    _sql("UPDATE shipments SET status = 'delivered' WHERE order_id = ?", shipped_order)
    assert shortage(shipped_order) == (0, 0)
    with pytest.raises(writes.IntegrityRejected, match="do not equal the shortage"):
        produce(shipped_order)
    refused = production_order_create.check_invariants(
        {"order_id": shipped_order, "lines": lines, "due_date": "2027-01-15"}, {}, read_tools, {})
    assert [r.id for r in refused if not r.passed] == ["quantity_equals_shortage"]  # the gateway refuses it too
