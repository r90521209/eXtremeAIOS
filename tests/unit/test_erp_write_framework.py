"""XAIOS-51: ERP write framework (single transaction, idempotency, self-checks, preview, faults).

The stand-in operations here exist only in tests.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from aios.adapters.erp.mock import write_framework as framework
from aios.common import context
from aios.tools import demo

TENANT = "demo-tw-mfg"
JOURNAL = "INSERT INTO gl_entries (entry_no, period, account_id, debit, credit) VALUES (?, '2026-12', ?, ?, ?)"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path
    context._reset_for_tests()


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _count(table: str) -> int:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def _run(apply: Callable[[sqlite3.Connection], None], key: str = "k-1", **options: Any) -> dict[str, Any]:
    def operation(connection: sqlite3.Connection) -> dict[str, Any]:
        apply(connection)
        return {"document_id": "X"}

    return framework.execute("stand_in", key, {"n": 1}, operation, **options)


def _orphan(connection: sqlite3.Connection) -> None:
    # Deferred so that the insert itself succeeds and only a later check can refuse it.
    connection.execute("PRAGMA defer_foreign_keys = ON")
    connection.execute("INSERT INTO quotations (id, customer_id) VALUES ('Q-ORPHAN', 'C-NONE')")


def _negative_stock(column: str) -> Callable[[sqlite3.Connection], None]:
    def apply(connection: sqlite3.Connection) -> None:
        # The table's CHECK constraint is switched off to prove the framework's own check.
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(f"UPDATE inventory SET {column} = -1 WHERE product_id = 'P-CN-0401'")

    return apply


def _journal(*lines: tuple[str, float, float]) -> Callable[[sqlite3.Connection], None]:
    def apply(connection: sqlite3.Connection) -> None:
        for entry_no, debit, credit in lines:
            connection.execute(JOURNAL, (entry_no, "1101", debit, credit))

    return apply


BAD = {
    "foreign_key": ("foreign_key", _orphan),
    "negative_on_hand": ("inventory", _negative_stock("on_hand")),
    "negative_reserved": ("inventory", _negative_stock("reserved")),
    "unbalanced": ("balance", _journal(("J-1", 100, 0), ("J-1", 0, 99.99))),
    "unbalanced_per_entry": ("balance", _journal(("J-1", 100, 0), ("J-2", 0, 100))),
    "infinite_amount": ("balance", _journal(("J-1", float("inf"), 0), ("J-1", 0, float("inf")))),
}


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("case", sorted(BAD))
def test_self_checks_refuse_and_leave_nothing(erp: Path, case: str, preview: bool):
    check, apply = BAD[case]
    before = _dump()
    with pytest.raises(framework.IntegrityRejected) as caught:
        _run(apply, preview=preview)
    assert caught.value.check == check
    assert _dump() == before


def test_balanced_journal_is_compared_in_decimal(erp: Path):
    # As floats 0.1 + 0.2 != 0.3; as money the entry balances.
    _run(_journal(("J-1", 0.1, 0), ("J-1", 0.2, 0), ("J-1", 0, 0.3)))
    assert _count("gl_entries") == 3
    assert _count("idempotency") == 1


def test_database_constraints_are_integrity_rejections(erp: Path):
    before = _dump()
    with pytest.raises(framework.IntegrityRejected) as caught:
        _run(lambda c: c.execute("UPDATE inventory SET on_hand = -1"))
    assert caught.value.check == "constraint"
    assert _dump() == before


def test_failure_between_two_tables_rolls_back_the_first(erp: Path):
    def apply(connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-1001')")
        raise RuntimeError("boom before the second table")

    before = _dump()
    with pytest.raises(RuntimeError, match="boom"):
        _run(apply)
    assert _dump() == before
    assert _count("idempotency") == 0


def test_failure_of_the_idempotency_record_rolls_back_the_business_write(erp: Path):
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute(
            "CREATE TRIGGER no_record BEFORE INSERT ON idempotency BEGIN SELECT RAISE(ABORT, 'no'); END"
        )
    before = _dump()
    with pytest.raises(framework.IntegrityRejected):
        _run(lambda c: c.execute("INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-1001')"))
    assert _dump() == before


def test_write_lock_is_held_from_the_start(erp: Path):
    """Two callers with the same key cannot both pass the idempotency lookup."""
    seen: list[str] = []

    def apply(_: sqlite3.Connection) -> None:
        with closing(sqlite3.connect(db.database_path(), timeout=0, isolation_level=None)) as other:
            try:
                other.execute("BEGIN IMMEDIATE")
                seen.append("second writer got in")
            except sqlite3.OperationalError as exc:
                seen.append(str(exc))

    _run(apply)
    assert seen == ["database is locked"]


@pytest.mark.parametrize("key", ["", "   ", None, 7])
def test_a_write_needs_an_idempotency_key(erp: Path, key: Any):
    before = _dump()
    with pytest.raises(framework.IntegrityRejected):
        _run(lambda c: c.execute("DELETE FROM inventory"), key=key)
    assert _dump() == before


def test_a_key_recorded_for_another_operation_is_refused_even_if_the_request_matches(erp: Path):
    _run(lambda _: None)
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE idempotency SET operation = 'another_operation'")
    with pytest.raises(framework.IdempotencyConflict, match="another_operation"):
        _run(lambda _: None)


@pytest.mark.parametrize("stored", [None, "not json", '{"result": {}}', "[]"])
def test_unreadable_idempotency_record_is_never_executed_again(erp: Path, stored: str | None):
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("INSERT INTO idempotency VALUES ('k-1', 'stand_in', ?)", (stored,))
    before = _dump()
    with pytest.raises(framework.IdempotencyConflict):
        _run(lambda c: c.execute("DELETE FROM inventory"))
    assert _dump() == before
