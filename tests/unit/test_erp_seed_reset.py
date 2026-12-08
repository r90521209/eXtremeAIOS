"""XAIOS-48: mock ERP tables, seed loading, ``demo reset``, read-only and read-write connections."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.adapters.erp.mock import db, seed
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
SEED_FILE = REPO / "config" / "tenants" / TENANT / "master-data" / "seed.yaml"
TABLES = {
    "customers", "products", "price_breaks", "inventory", "quotations",
    "sales_orders", "outbox", "events", "idempotency", "clock", "scheduled_events", "gl_entries",
}
EMPTY_AFTER_RESET = ("quotations", "sales_orders", "outbox", "events", "idempotency", "scheduled_events", "gl_entries")


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


@pytest.fixture
def loaded(data_root: Path) -> Path:
    assert demo.main(["reset"]) == 0
    return data_root


def _seed() -> dict[str, Any]:
    return yaml.safe_load(SEED_FILE.read_text(encoding="utf-8"))


def _select(sql: str) -> list[dict[str, Any]]:
    with closing(db.connect_readonly()) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql)]


def _write(*statements: str) -> None:
    with closing(db.connect_readwrite()) as connection, connection:
        for statement in statements:
            connection.execute(statement)


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _tables() -> set[str]:
    return {r["name"] for r in _select("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _columns(table: str) -> set[str]:
    return {r["name"] for r in _select(f"SELECT name FROM pragma_table_info('{table}')")}


def test_reset_module_entry_point_uses_data_dir_and_leaves_repo_var_alone(data_root: Path):
    def repo_var() -> list[tuple[str, int]]:
        return sorted((str(p), p.stat().st_mtime_ns) for p in (REPO / "var").rglob("*"))

    before = repo_var()
    result = subprocess.run(
        [sys.executable, "-m", "aios.tools.demo", "reset"],
        env={**os.environ, "PYTHONPATH": str(REPO / "services")},
        cwd=data_root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (data_root / TENANT / "erp.sqlite").is_file()
    assert db.database_path() == data_root / TENANT / "erp.sqlite"
    assert repo_var() == before


def test_tables_and_columns(loaded: Path):
    assert _tables() == TABLES
    expected = {
        "customers": {"id", "name", "tax_id", "contact_name", "contact_email", "registered_address",
                      "payment_terms", "credit_limit_twd", "ar_open_twd", "ar_overdue_twd", "status"},
        "products": {"id", "name", "uom", "std_cost_twd", "lead_time_days"},
        "price_breaks": {"product_id", "min_qty", "unit_price", "currency"},
        "inventory": {"product_id", "on_hand", "reserved"},
        "quotations": {"id", "case_id", "customer_id", "lines", "payment_terms", "valid_until", "status"},
        "sales_orders": {"id", "case_id", "customer_id", "source_document_id", "lines",
                         "payment_terms", "credit_status", "status"},
        "outbox": {"id", "case_id", "customer_id", "recipient", "template", "content",
                   "related_document_id", "status"},
        "events": {"seq", "type", "case_id", "related_document_id", "content", "occurred_at",
                   "processed", "source"},
        "idempotency": {"key", "operation", "result"},
        "clock": {"id", "sim_time"},
        "scheduled_events": {"seq", "type", "case_id", "related_document_id", "content", "due_at", "source", "fired"},
        "gl_entries": {"entry_no", "case_id", "period", "account_id", "debit", "credit", "reference_id"},
    }
    assert {table: _columns(table) for table in TABLES} == expected


def test_seed_rows_match_exactly(loaded: Path):
    source = _seed()
    customers = [
        {
            **{k: v for k, v in c.items() if k != "contact"},
            "contact_name": c["contact"]["name"],
            "contact_email": c["contact"]["email"],
            "registered_address": None,
        }
        for c in source["customers"]
    ]
    breaks = [
        {"product_id": p["product_id"], "currency": p["currency"], **b}
        for p in source["price_list"]
        for b in p["breaks"]
    ]
    assert _select("SELECT * FROM customers ORDER BY id") == sorted(customers, key=lambda r: r["id"])
    assert _select("SELECT * FROM products ORDER BY id") == sorted(
        source["products"], key=lambda r: r["id"]
    )
    assert _select("SELECT * FROM price_breaks ORDER BY product_id, min_qty") == sorted(
        breaks, key=lambda r: (r["product_id"], r["min_qty"])
    )
    assert _select("SELECT * FROM inventory ORDER BY product_id") == sorted(
        source["inventory"], key=lambda r: r["product_id"]
    )
    prospect = _select("SELECT tax_id, payment_terms FROM customers WHERE id = 'C-1003'")
    assert prospect == [{"tax_id": None, "payment_terms": None}]
    assert _select("SELECT tax_id FROM customers WHERE id = 'C-1001'") == [{"tax_id": "00000001"}]


def test_reset_again_clears_documents_and_restores_master_data(loaded: Path):
    original = _dump()
    _write(
        "INSERT INTO quotations (id, case_id, customer_id) VALUES ('Q-1', 'CASE-1', 'C-1001')",
        "INSERT INTO sales_orders (id, customer_id) VALUES ('SO-1', 'C-1001')",
        "INSERT INTO outbox (id, customer_id) VALUES ('M-1', 'C-1001')",
        "INSERT INTO events (type) VALUES ('x')",
        "INSERT INTO gl_entries (entry_no, period, account_id, debit, credit) VALUES ('J', 'p', '1101', 1, 0)",
        "INSERT INTO idempotency (key, operation) VALUES ('k', 'op')",
        "UPDATE inventory SET on_hand = 1 WHERE product_id = 'P-CN-0401'",
    )
    assert demo.main(["reset"]) == 0
    for table in EMPTY_AFTER_RESET:
        assert _select(f"SELECT * FROM {table}") == [], table
    assert _dump() == original


def _bad_inventory(source: dict[str, Any]) -> None:
    source["inventory"].append({"product_id": "P-NONE", "on_hand": 1, "reserved": 0})


def _negative_inventory(source: dict[str, Any]) -> None:
    source["inventory"][-1]["on_hand"] = -1


def _missing_key(source: dict[str, Any]) -> None:
    del source["products"][0]["uom"]


@pytest.mark.parametrize("damage", [_bad_inventory, _negative_inventory, _missing_key])
def test_failed_load_changes_nothing(loaded: Path, tmp_path: Path, damage):
    _write("INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-1001')")
    before = _dump()
    source = _seed()
    damage(source)
    bad = tmp_path / "bad-seed.yaml"
    bad.write_text(yaml.safe_dump(source, allow_unicode=True), encoding="utf-8", newline="")
    with pytest.raises(seed.SeedError):
        seed.reset(bad)
    assert _dump() == before


def test_failed_first_load_leaves_no_data_and_tool_exits_non_zero(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    source = _seed()
    _bad_inventory(source)
    bad = tmp_path / "bad-seed.yaml"
    bad.write_text(yaml.safe_dump(source, allow_unicode=True), encoding="utf-8", newline="")
    monkeypatch.setattr(seed, "seed_path", lambda: bad)
    assert demo.main(["reset"]) == 1
    assert "reset failed" in capsys.readouterr().err
    assert _tables() == set()


def test_invalid_context_exits_non_zero(data_root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AIOS_TENANT")
    assert demo.main(["reset"]) == 4
    assert list(data_root.iterdir()) == []


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO idempotency (key, operation) VALUES ('k', 'op')",
        "UPDATE inventory SET on_hand = 1",
        "DELETE FROM price_breaks",
        "CREATE TABLE extra (id INTEGER)",
    ],
)
def test_readonly_connection_rejects_writes(loaded: Path, statement: str):
    before = _dump()
    with closing(db.connect_readonly()) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(statement)
        assert connection.execute("SELECT count(*) FROM customers").fetchone()[0] == 3
    assert _dump() == before


@pytest.mark.parametrize(
    "statement",
    [
        "ATTACH '{db}' AS w",
        "ATTACH '{uri}?mode=rw' AS w",
        "ATTACH '{other}' AS w",
        "VACUUM INTO '{other}'",
        "VACUUM INTO '{uri_other}?mode=rwc'",
    ],
)
def test_readonly_connection_cannot_reach_a_writable_file(loaded: Path, statement: str):
    database = db.database_path().resolve()
    other = database.with_name("other.sqlite")
    sql = statement.format(
        db=database.as_posix(), uri=database.as_uri(), other=other.as_posix(), uri_other=other.as_uri()
    )
    before = database.read_bytes()
    files = sorted(database.parent.iterdir())
    with closing(db.connect_readonly()) as connection:
        connection.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="too many attached databases"):
            connection.execute(sql)
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            connection.execute("UPDATE w.inventory SET on_hand = 1")
        connection.commit()
    assert database.read_bytes() == before
    assert sorted(database.parent.iterdir()) == files


def test_readwrite_commit_is_visible_to_readonly(loaded: Path):
    _write("INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-1001')")
    assert _select("SELECT id FROM quotations") == [{"id": "Q-1"}]


@pytest.mark.parametrize("connect", [db.connect_readonly, db.connect_readwrite])
def test_connections_do_not_create_a_missing_database(data_root: Path, connect):
    with pytest.raises(sqlite3.OperationalError):
        connect()
    assert list(data_root.iterdir()) == []


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO price_breaks VALUES ('P-NONE', 1, 1, 'TWD')",
        "INSERT INTO inventory VALUES ('P-NONE', 1, 0)",
        "INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-NONE')",
        "INSERT INTO sales_orders (id, customer_id) VALUES ('SO-1', 'C-NONE')",
        "INSERT INTO outbox (id, customer_id) VALUES ('M-1', 'C-NONE')",
    ],
)
def test_foreign_keys_enforced(loaded: Path, statement: str):
    before = _dump()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _write(statement)
    assert _dump() == before


@pytest.mark.parametrize(
    "statements",
    [
        ("UPDATE inventory SET on_hand = -1 WHERE product_id = 'P-CN-0401'",),
        ("UPDATE inventory SET reserved = -1 WHERE product_id = 'P-CN-0401'",),
        ("UPDATE inventory SET on_hand = 'abc' WHERE product_id = 'P-CN-0401'",),
        ("DELETE FROM inventory", "INSERT INTO inventory VALUES ('P-CN-0401', -1, 0)"),
        ("DELETE FROM inventory", "INSERT INTO inventory VALUES ('P-CN-0401', 0, -1)"),
    ],
)
def test_negative_inventory_rejected(loaded: Path, statements: tuple[str, ...]):
    before = _dump()
    with pytest.raises(sqlite3.IntegrityError):
        _write(*statements)
    assert _dump() == before
