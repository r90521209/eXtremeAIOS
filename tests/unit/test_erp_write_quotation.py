"""XAIOS-51: create_quotation / cancel_quotation and write-failure injection."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, writes
from aios.common import context, ids
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
LINES = [{"product_id": "P-CN-0401", "qty": 100, "unit_price": 12.0}, {"product_id": "P-SW-1201", "qty": 2.5}]
ORDER = {
    "case_id": "CASE-1",
    "customer_id": "C-1001",
    "lines": LINES,
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary repository root (tenant config copy) and data root, database loaded."""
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


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _rows(sql: str) -> list[tuple[Any, ...]]:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(sql).fetchall()


def _count(table: str) -> int:
    return _rows(f"SELECT count(*) FROM {table}")[0][0]


def _issue(writer: writes.MockErpWriter, key: str = "k-1", **changes: Any) -> dict[str, Any]:
    return writer.create_quotation(key, **{**ORDER, **changes})


def test_create_writes_one_issued_quotation_and_the_idempotency_record(erp: Path):
    result = _issue(writes.MockErpWriter())

    quotation_id = result["document_id"]
    assert quotation_id.startswith("Q-")
    ids.ulid_timestamp_ms(quotation_id[2:])
    [row] = _rows("SELECT id, case_id, customer_id, lines, payment_terms, valid_until, status FROM quotations")
    assert row[:3] == (quotation_id, "CASE-1", "C-1001")
    assert json.loads(row[3]) == LINES
    assert row[4:] == ("eom30", "2026-12-31", "issued")
    assert result["changes"][0]["row"]["lines"] == LINES
    [(key, operation, record)] = _rows("SELECT key, operation, result FROM idempotency")
    assert (key, operation) == ("k-1", "create_quotation")
    assert json.loads(record)["result"] == result


def test_previews_leave_no_trace_and_match_the_real_write(erp: Path):
    writer = writes.MockErpWriter()
    before = _dump()
    preview = _issue(writer, preview=True)
    assert _dump() == before
    assert preview["document_id"] == "PREVIEW"

    real = _issue(writer)  # the preview did not consume the key
    assert _count("quotations") == 1
    assert json.loads(json.dumps(real).replace(real["document_id"], "PREVIEW")) == preview

    before = _dump()
    cancel_preview = writer.cancel_quotation("k-2", quotation_id=real["document_id"], preview=True)
    assert _dump() == before
    assert writer.cancel_quotation("k-2", quotation_id=real["document_id"]) == cancel_preview
    assert _rows("SELECT status FROM quotations") == [("cancelled",)]
