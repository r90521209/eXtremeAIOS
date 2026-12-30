"""XAIOS-268: completions that must not happen are refused before anything is written.

One test per acceptance criterion (D45; AC1 is in tests/integration/test_production_completion.py).
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, writes
from aios.adapters.erp.mock.customer_input import record_customer_input
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
PRODUCT = "P-CN-0401"
CASE = "CASE-A"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "repo"
    shutil.copytree(REPO / TENANT_DIR, root / TENANT_DIR)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path / "data"
    context._reset_for_tests()


def _work_order(writer: writes.MockErpWriter, name: str, held: int = 0) -> tuple[str, str]:
    """A released order of 10 pieces, ``held`` of them reserved, the rest on a work order; (order id, work order id)."""
    lines: list[dict[str, Any]] = [{"product_id": PRODUCT, "qty": 10, "unit_price": 12.0}]
    quote = writer.create_quotation(f"{name}-quote", case_id=CASE, customer_id="C-1001", lines=lines,
                                    payment_terms="eom30", valid_until="2026-12-31")["document_id"]
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE quotations SET status = 'accepted' WHERE id = ?", (quote,))
    order = writer.create_sales_order(f"{name}-order", case_id=CASE, customer_id="C-1001", source_document_id=quote,
                                      lines=lines, payment_terms="eom30")["document_id"]
    writer.set_order_credit_status(f"{name}-credit", case_id=CASE, order_id=order, credit_status="released")
    if held:
        writer.reserve_stock(f"{name}-held", case_id=CASE, order_id=order, lines=[{"product_id": PRODUCT, "qty": held}])
    work_order = writer.create_production_order(f"{name}-work", case_id=CASE, order_id=order,
                                                lines=[{"product_id": PRODUCT, "qty": 10 - held}],
                                                due_date="2027-01-15")["document_id"]
    return order, work_order


def _complete(case_id: str, work_order: str, transaction_id: str) -> dict[str, Any]:
    return record_customer_input(
        "production_completion", {"case_id": case_id, "production_order_id": work_order},
        {"type": "demo_operator", "entered_by": "demo-operator", "transaction_id": transaction_id})


def _snapshot(data_dir: Path) -> tuple[Any, ...]:
    tables = ("production_orders", "inventory", "reservations", "events", "idempotency")
    with closing(db.connect_readonly()) as connection:
        rows = [connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in tables]
    evidence = sorted((path.name, path.read_bytes()) for path in (data_dir / TENANT / "evidence").glob("*.jsonl"))
    return (*rows, evidence)


def test_ac2_refused_completions_write_nothing(data_dir: Path) -> None:
    writer = writes.MockErpWriter()
    _, done = _work_order(writer, "done")
    assert "error" not in _complete(CASE, done, "first")
    _, other = _work_order(writer, "other")
    _, cancelled = _work_order(writer, "cancelled")
    writer.cancel_production_order("cancel", production_order_id=cancelled)
    order, over = _work_order(writer, "over", held=2)
    two = [{"product_id": PRODUCT, "qty": 2}]
    writer.release_shipment("ship", case_id=CASE, order_id=order, lines=two, ship_to="address")
    writer.reserve_stock("reserve", case_id=CASE, order_id=order, lines=two)  # 2 + 2 + 8: too many only together

    before = _snapshot(data_dir)
    assert before[-1], "the accepted completion must have left evidence, or the comparison proves nothing"
    refusals = [(CASE, done, "INVALID_STATUS", ("'completed', not released",)),
                ("CASE-B", other, "NOT_FOUND", ()),
                (CASE, cancelled, "INVALID_STATUS", ("'cancelled', not released",)),
                (CASE, over, "INVALID_STATUS", (PRODUCT, "reserved 2", "shipped 2", "produced 8", "ordered 10"))]
    for number, (case_id, work_order, code, parts) in enumerate(refusals):
        result = _complete(case_id, work_order, f"refused-{number}")
        assert result.get("error", {}).get("code") == code, result
        assert all(part in result["error"]["message"] for part in parts), result
        assert _snapshot(data_dir) == before, work_order
