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

__all__ = ["SeedError", "align_dates", "late_posting", "reset", "seed_period"]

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
        # R2R master data (XAIOS-203). The ledger, stock and bank lines of a period come with `seed_period`, not here.
        "entities": [
            {
                "id": e["id"],
                "name": e["name"],
                "role": e["role"],
                "currency": e["currency"],
                "owned_by": e.get("owned_by"),
                "ownership_pct": e.get("ownership_pct"),
            }
            for e in seed["entities"]
        ],
        "intercompany_pairs": [
            {key: p[key] for key in ("entity_a", "entity_b", "receivable_account", "payable_account")}
            for p in seed["intercompany_pairs"]
        ],
        "gl_accounts": [
            {
                "id": a["id"],
                "name": a["name"],
                "category": seed["gl_account_attributes"][a["id"]]["category"],
                "control_for": seed["gl_account_attributes"][a["id"]].get("control_for"),
                "is_active": 1,
            }
            for a in (*seed["gl_accounts"], *seed["gl_accounts_p2p"], *seed["gl_accounts_r2r"])
        ],
        "account_mapping": [
            {"account_id": m["account"], "line": m["line"], "cash_flow_category": m["cash_flow"]}
            for m in seed["account_mapping"]
        ],
        "periods": [
            {"period": p["period"], "entity_id": p["entity_id"], "status": p["status"]} for p in seed["periods"]
        ],
        "journal_templates": [
            {
                "id": t["id"],
                "basis_type": t["basis_type"],
                "debit_account": t["debit"],
                "credit_account": t["credit"],
                "entities": json.dumps(t["entities"]),
            }
            for t in seed["journal_templates"]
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
        connection = sqlite3.connect(target, timeout=db.BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            _rebuild(connection, rows)
            connection.execute("COMMIT")
        finally:
            connection.close()  # an uncommitted transaction is rolled back
    except (OSError, sqlite3.Error) as exc:
        raise SeedError(f"cannot load seed data into {target}: {exc}") from exc
    return {table: len(table_rows) for table, table_rows in rows.items()}


def _period_rows(dataset: dict[str, Any], period: str) -> dict[str, list[dict[str, Any]]]:
    """Table name to rows of one fixed period dataset of the seed; every journal must balance."""
    entity = dataset["entity_id"]
    ledger: list[dict[str, Any]] = []
    for journal in dataset["journals"]:
        lines = journal["lines"]
        if sum(line.get("debit", 0) for line in lines) != sum(line.get("credit", 0) for line in lines):
            raise SeedError(f"seed journal {journal['entry_no']} does not balance")
        for line in lines:
            ledger.append(
                {
                    "entry_no": journal["entry_no"],
                    "case_id": None,
                    "period": journal["period"],
                    "account_id": line["account"],
                    "debit": float(line.get("debit", 0)),
                    "credit": float(line.get("credit", 0)),
                    "reference_id": journal["reference_id"],
                    "entity_id": entity,
                }
            )
    return {
        "gl_entries": ledger,
        "bank_statement_lines": [{**line, "case_id": None, "entity_id": entity} for line in dataset["bank_statement_lines"]],
        "stock_p2p": [
            {"id": s["material_id"], "in_inspection": 0.0, "unrestricted": float(s["unrestricted"]), "blocked": 0.0}
            for s in dataset["stock"]
        ],
        "fixed_assets": [{**asset, "entity_id": entity} for asset in dataset["fixed_assets"]],
        "open_items": [{**item, "entity_id": entity} for item in dataset["open_items"]],
        "contract_liability_schedule": [
            {**row, "period": period, "entity_id": entity} for row in dataset["contract_liability_schedule"]
        ],
        "calculation_bases": [
            {
                "id": b["id"],
                "basis_type": b["basis_type"],
                "period": period,
                "entity_id": entity,
                "amount_twd": b["amount_twd"],
                "lines": json.dumps(b["lines"], ensure_ascii=False),
            }
            for b in dataset["calculation_bases"]
        ],
    }


def seed_period(period: str, seed_file: Path | None = None) -> dict[str, int]:
    """Load the fixed dataset of ``period`` (opening balances, transactions, bases) into the reset database.

    The seed holds ``period_dataset`` (the first period, with the opening balances) and ``later_period_datasets``.

    One transaction: all or nothing. Loading twice is a no-op (returns an empty dict): the dataset is recognised by
    the entry number of its first journal. It is a demo tool, not a business write, like :func:`reset`.
    """
    source = seed_path() if seed_file is None else seed_file
    try:
        seed = yaml.safe_load(source.read_text(encoding="utf-8"))
        datasets = {d["period"]: d for d in (seed["period_dataset"], *seed.get("later_period_datasets", []))}
        if period not in datasets:
            raise SeedError(f"the seed holds the datasets of the periods {', '.join(datasets)}, not {period}")
        dataset = datasets[period]
        rows = _period_rows(dataset, period)
        first = dataset["journals"][0]["entry_no"]
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError, IndexError) as exc:
        raise SeedError(f"cannot read the period dataset from {source}: {exc!r}") from exc
    try:
        connection = sqlite3.connect(database_path(), timeout=db.BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM gl_entries WHERE entry_no = ?", (first,)).fetchone() is not None:
                connection.execute("ROLLBACK")
                return {}
            for table, table_rows in rows.items():
                for row in table_rows:
                    columns = ", ".join(row)
                    values = ", ".join(f":{column}" for column in row)
                    connection.execute(f"INSERT INTO {table} ({columns}) VALUES ({values})", row)
            connection.execute("COMMIT")
        finally:
            connection.close()  # an uncommitted transaction is rolled back
    except (OSError, sqlite3.Error) as exc:
        raise SeedError(f"cannot load the period dataset into {database_path()}: {exc}") from exc
    return {table: len(table_rows) for table, table_rows in rows.items()}


LATE_POSTING = (("6300", 1000.0, 0.0), ("2201", 0.0, 1000.0))  # account, debit, credit


def late_posting(period: str, entity: str, entry_no: str) -> None:
    """One balanced entry that reaches the ledger of ``period`` from outside (XAIOS-208, scenario R15).

    A demo tool, not a business write, like :func:`seed_period`: it stands for something that happened outside the
    agents' reach, and no MCP tool or gateway action calls it. A locked or unknown period is refused.
    """
    try:
        connection = sqlite3.connect(database_path(), timeout=db.BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM periods WHERE period = ? AND entity_id = ?", (period, entity)
            ).fetchone()
            if row is None or row[0] == "locked":
                raise SeedError(f"nothing is posted: the period {period} of {entity} is "
                                f"{'unknown' if row is None else 'locked'}")
            connection.executemany(
                "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id, "
                "entity_id) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)",
                [(entry_no, period, account, debit, credit, entry_no, entity)
                 for account, debit, credit in LATE_POSTING],
            )
            connection.execute("COMMIT")
        finally:
            connection.close()  # an uncommitted transaction is rolled back
    except (OSError, sqlite3.Error) as exc:
        raise SeedError(f"cannot post into {database_path()}: {exc}") from exc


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
