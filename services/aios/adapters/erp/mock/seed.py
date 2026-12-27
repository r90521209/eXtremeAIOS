"""Rebuild the mock ERP database from the seed data (demo tool; not a business write).

:func:`reset` drops everything, creates the tables of ``schema.sql`` and loads the seed in
one transaction: it either succeeds completely or leaves the database as it was. It only
touches the ERP database file, never policy or evidence.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock import db, sim_clock
from aios.adapters.erp.mock.db import database_path, seed_path
from aios.common import clock

__all__ = ["SeedError", "align_dates", "reset"]

_SCHEMA_FILE = Path(__file__).with_name("schema.sql")
# Date-dependent seed values are written relative to the start date of the demo (XAIOS-210), so they keep
# their meaning in any year: a budget ``period`` of ``start-year`` is the year of the start date, a bank
# account ``changed_at`` of ``start-9d`` is nine days before it. Any other value is taken as written.
_START_YEAR = "start-year"
_DAYS_BEFORE_START = re.compile(r"start-(\d+)d")


class SeedError(Exception):
    """The reset failed; nothing was changed in the database."""


def _period(value: Any, today: date) -> str:
    return str(today.year) if value == _START_YEAR else str(value)


def _changed_at(value: Any, today: date) -> str:
    found = _DAYS_BEFORE_START.fullmatch(str(value))
    return (today - timedelta(days=int(found[1]))).isoformat() if found else str(value)


def _start_date() -> date:
    """The date the demo starts on: ``clock_start`` of the ERP adapter config, or today with a real clock."""
    try:
        if sim_clock.clock_mode() == "real":
            return clock.SystemClock().now().date()
        raw = db.adapter_config()["world_simulation"]["clock_start"]
        return (raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))).date()
    except (sim_clock.ClockError, KeyError, TypeError, ValueError) as exc:
        raise SeedError(f"cannot find the start date of the demo: {exc!r}") from exc


def _rows(seed: dict[str, Any], today: date) -> dict[str, list[dict[str, Any]]]:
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
            {
                **{key: c[key] for key in ("id", "name", "budget_twd", "committed_twd", "spent_twd")},
                "period": _period(c["period"], today),
            }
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
                "bank_account_changed_at": _changed_at(s["bank_account"]["changed_at"], today),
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
    today = _start_date()
    try:
        rows = _rows(yaml.safe_load(source.read_text(encoding="utf-8")), today)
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


def align_dates(today: date, seed_file: Path | None = None) -> int:
    """Re-date the date-dependent seed values (see ``_START_YEAR``) to ``today``; return the rows changed.

    For a demo that moves the simulated clock after the reset: the budget period becomes the year of
    ``today`` and a recently changed bank account is again as many days before ``today`` as the seed says.
    Only rows whose seed value is relative are touched; amounts and every other row stay as they are.
    """
    source = seed_path() if seed_file is None else seed_file
    try:
        seed = yaml.safe_load(source.read_text(encoding="utf-8"))
        periods = [(_period(c["period"], today), c["id"]) for c in seed["cost_centers"] if c["period"] == _START_YEAR]
        changes = [
            (_changed_at(s["bank_account"]["changed_at"], today), s["id"])
            for s in seed["suppliers"]
            if _DAYS_BEFORE_START.fullmatch(str(s["bank_account"]["changed_at"]))
        ]
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError) as exc:
        raise SeedError(f"cannot read seed data from {source}: {exc!r}") from exc
    try:
        with closing(db.connect_readwrite()) as connection, connection:
            connection.executemany("UPDATE cost_centers SET period = ? WHERE id = ?", periods)
            connection.executemany("UPDATE suppliers SET bank_account_changed_at = ? WHERE id = ?", changes)
    except sqlite3.Error as exc:
        raise SeedError(f"cannot re-date the seed data: {exc}") from exc
    return len(periods) + len(changes)
