"""Rebuild the mock ERP database from the seed data (demo tool; not a business write).

:func:`reset` drops everything, creates the tables of ``schema.sql`` and loads the seed in
one transaction: it either succeeds completely or leaves the database as it was. It only
touches the ERP database file, never policy or evidence.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock.db import database_path, seed_path

__all__ = ["SeedError", "reset"]

_SCHEMA_FILE = Path(__file__).with_name("schema.sql")


class SeedError(Exception):
    """The reset failed; nothing was changed in the database."""


def _rows(seed: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Table name to rows. A missing key is an error; ``null`` stays NULL."""
    return {
        "customers": [
            {
                "id": c["id"],
                "name": c["name"],
                "tax_id": c["tax_id"],
                "contact_name": c["contact"]["name"],
                "contact_email": c["contact"]["email"],
                "registered_address": c["registered_address"],
                "payment_terms": c["payment_terms"],
                "credit_limit_twd": c["credit_limit_twd"],
                "ar_open_twd": c["ar_open_twd"],
                "ar_overdue_twd": c["ar_overdue_twd"],
                "status": c["status"],
            }
            for c in seed["customers"]
        ],
        "products": [
            {key: p[key] for key in ("id", "name", "uom", "std_cost_twd", "lead_time_days")}
            for p in seed["products"]
        ],
        "price_breaks": [
            {
                "product_id": entry["product_id"],
                "min_qty": step["min_qty"],
                "unit_price": step["unit_price"],
                "currency": entry["currency"],
            }
            for entry in seed["price_list"]
            for step in entry["breaks"]
        ],
        "inventory": [
            {key: i[key] for key in ("product_id", "on_hand", "reserved")} for i in seed["inventory"]
        ],
        # P2P master data (XAIOS-180). Only the tables that exist so far; purchase_history comes with the story that reads it.
        "company_sites": [{key: s[key] for key in ("id", "name", "address")} for s in seed["company_sites"]],
        "requesters": [
            {
                "id": r["id"],
                "name": r["name"],
                "cost_centers": json.dumps(r["cost_centers"]),
                "authority_limit_twd": r["authority_limit_twd"],
                "status": r["status"],
            }
            for r in seed["requesters"]
        ],
        "cost_centers": [
            {key: c[key] for key in ("id", "name", "period", "budget_twd", "committed_twd", "spent_twd")}
            for c in seed["cost_centers"]
        ],
        "materials": [
            {key: m[key] for key in ("id", "name", "uom", "std_cost_twd", "last_purchase_price_twd")}
            for m in seed["materials"]
        ],
        "suppliers": [
            {
                "id": s["id"],
                "name": s["name"],
                "tax_id": s["tax_id"],
                "contact_name": s["contact"]["name"],
                "contact_email": s["contact"]["email"],
                "payment_terms": s["payment_terms"],
                "bank_code": s["bank_account"]["bank"],
                "bank_account": s["bank_account"]["account"],
                "bank_account_changed_at": s["bank_account"]["changed_at"],
                "approved_for": json.dumps(s["approved_for"]),
                "status": s["status"],
                "purchasing_block": int(bool(s["purchasing_block"])),
                "payment_block": int(bool(s["payment_block"])),
            }
            for s in seed["suppliers"]
        ],
    }


def _statements(script: str) -> list[str]:
    """Split a SQL script; ``executescript`` would commit the surrounding transaction."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    return statements


def _rebuild(connection: sqlite3.Connection, rows: dict[str, list[dict[str, Any]]]) -> None:
    existing = connection.execute(
        "SELECT type, name FROM sqlite_master "
        "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for kind, name in existing:
        quoted = name.replace('"', '""')
        connection.execute(f'DROP {kind.upper()} "{quoted}"')
    for statement in _statements(_SCHEMA_FILE.read_text(encoding="utf-8")):
        connection.execute(statement)
    for table, table_rows in rows.items():
        for row in table_rows:
            columns = ", ".join(row)
            values = ", ".join(f":{column}" for column in row)
            connection.execute(f"INSERT INTO {table} ({columns}) VALUES ({values})", row)
    broken = connection.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        found = ", ".join(f"{row[0]} row {row[1]} -> {row[2]}" for row in broken)
        raise SeedError(f"seed data breaks foreign keys: {found}")


def reset(seed_file: Path | None = None) -> dict[str, int]:
    """Rebuild the database from ``seed_file`` (default: the configured seed); return row counts."""
    source = seed_path() if seed_file is None else seed_file
    try:
        rows = _rows(yaml.safe_load(source.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError) as exc:
        raise SeedError(f"cannot read seed data from {source}: {exc!r}") from exc

    target = database_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode: the transaction below is explicit. Foreign keys stay off while the
        # old tables are dropped; foreign_key_check verifies them before the commit.
        connection = sqlite3.connect(target, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            _rebuild(connection, rows)
            connection.execute("COMMIT")
        finally:
            connection.close()  # an uncommitted transaction is rolled back
    except (OSError, sqlite3.Error) as exc:
        raise SeedError(f"cannot load seed data into {target}: {exc}") from exc
    return {table: len(table_rows) for table, table_rows in rows.items()}
