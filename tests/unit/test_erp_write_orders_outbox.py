"""XAIOS-52: create_sales_order / outbox_send."""

from __future__ import annotations

import inspect
import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_tools, writes
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
LINES = [{"product_id": "P-CN-0401", "qty": 100, "unit_price": 12.0}]
QUOTE = {"case_id": "CASE-1", "customer_id": "C-1001", "lines": LINES, "payment_terms": "eom30", "valid_until": "2026-12-31"}
ORDER = {"case_id": "CASE-1", "customer_id": "C-1001", "source_document_id": "", "lines": LINES, "payment_terms": "eom30"}


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "repo"
    shutil.copytree(REPO / TENANT_DIR, root / TENANT_DIR)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield root
    context._reset_for_tests()


def _rows(sql: str) -> list[tuple[Any, ...]]:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(sql).fetchall()


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _count(table: str) -> int:
    return _rows(f"SELECT count(*) FROM {table}")[0][0]


def _quote(writer: writes.MockErpWriter, key: str, status: str | None = "accepted", **changes: Any) -> str:
    quotation_id = writer.create_quotation(key, **{**QUOTE, **changes})["document_id"]
    if status is not None:
        _set_status(quotation_id, status)
    return quotation_id


def _set_status(quotation_id: str, status: str) -> None:
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE quotations SET status = ? WHERE id = ?", (status, quotation_id))


def _order(writer: writes.MockErpWriter, key: str, source: str, **changes: Any) -> dict[str, Any]:
    return writer.create_sales_order(key, **{**ORDER, "source_document_id": source, **changes})


def test_ac1_creates_open_credit_held_order_from_accepted_quotation(erp: Path):
    writer = writes.MockErpWriter()
    source = _quote(writer, "q-1")

    result = _order(writer, "k-1", source)

    assert result["document_type"] == "sales_order"
    assert result["document_id"].startswith("SO-")
    [row] = _rows("SELECT id, status, credit_status, source_document_id, requested_date FROM sales_orders")
    assert row == (result["document_id"], "open", "credit_hold", source, None)
    assert read_tools.get_document("sales_order", result["document_id"])["document"]["requested_date"] is None


def test_ac2_preview_leaves_no_trace_and_repeated_key_writes_once(erp: Path):
    writer = writes.MockErpWriter()
    source = _quote(writer, "q-1")
    before = _dump()

    preview = _order(writer, "k-1", source, preview=True)

    assert _dump() == before
    assert preview["document_id"] == "PREVIEW"
    first = _order(writer, "k-1", source)
    second = _order(writer, "k-1", source)
    assert first == second
    assert _count("sales_orders") == 1


def test_ac3_source_must_be_accepted_and_unused(erp: Path):
    writer = writes.MockErpWriter()
    source = _quote(writer, "q-1", status=None)

    with pytest.raises(writes.IntegrityRejected):
        _order(writer, "k-1", source)
    assert _count("sales_orders") == 0

    _set_status(source, "accepted")
    _order(writer, "k-2", source)
    assert _rows("SELECT status FROM sales_orders") == [("open",)]

    with pytest.raises(writes.IntegrityRejected):
        _order(writer, "k-3", source)
    assert _count("sales_orders") == 1


def test_ac4_outbox_recipient_comes_from_customer_master(erp: Path):
    writer = writes.MockErpWriter()
    own = _quote(writer, "q-1", status=None)
    other = _quote(writer, "q-2", status=None, customer_id="C-1002")
    email = _rows("SELECT contact_email FROM customers WHERE id = 'C-1001'")[0][0]

    writer.outbox_send(
        "k-1", case_id="CASE-1", to_customer_id="C-1001", template="quote_issued",
        variables={"a": 1}, related_document_id=own,
    )

    assert _rows("SELECT status, recipient, related_document_id FROM outbox") == [("sent", email, own)]
    assert "recipient" not in inspect.signature(writer.outbox_send).parameters
    with pytest.raises(writes.IntegrityRejected):
        writer.outbox_send(
            "k-2", case_id="CASE-1", to_customer_id="C-1001", template="quote_issued",
            variables={"a": 1}, related_document_id=other,
        )
    assert _count("outbox") == 1


def test_ac5_injected_failure_leaves_nothing_and_retry_succeeds(erp: Path):
    setup = writes.MockErpWriter()
    source = _quote(setup, "q-1")
    writer = writes.MockErpWriter({"create_sales_order": 1})
    idempotency_before = _count("idempotency")

    with pytest.raises(writes.InjectedFailure):
        _order(writer, "k-1", source)
    assert _count("sales_orders") == 0
    assert _count("idempotency") == idempotency_before

    _order(writer, "k-1", source)
    assert _count("sales_orders") == 1
