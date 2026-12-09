"""XAIOS-90: operations cannot end the transaction; database errors are ERP write errors.

The stand-in operations here exist only in tests. A8 (deliberate break): removing the
``_guard_transaction`` call must fail the A1/A2/A3 tests, removing the ``refused`` check must
fail the swallowed-refusal tests, removing the ``sqlite3.Error``
wrapping must fail the A5 tests.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, sim_clock, writes
from aios.adapters.erp.mock import write_framework as framework
from aios.common import context
from aios.tools import demo

ORDER = {
    "case_id": "CASE-1",
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 1}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}
ROW = "INSERT INTO quotations (id, customer_id) VALUES (?, 'C-1001')"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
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


def _run(apply: Callable[[sqlite3.Connection], object], **options: Any) -> dict[str, Any]:
    def operation(connection: sqlite3.Connection) -> dict[str, Any]:
        connection.execute(ROW, ("Q-FIRST",))
        apply(connection)
        return {"document_id": "Q-FIRST"}

    return framework.execute("stand_in", "k-1", {"n": 1}, operation, **options)


def _with_block(connection: sqlite3.Connection) -> None:
    with connection:
        pass


def _statement(sql: str) -> Callable[[sqlite3.Connection], object]:
    return lambda connection: connection.execute(sql)


ATTEMPTS: dict[str, Callable[[sqlite3.Connection], object]] = {
    "with_block": _with_block,
    "commit": lambda c: c.commit(),
    "rollback": lambda c: c.rollback(),
    "executescript_commit": lambda c: c.executescript("COMMIT;"),
    # Harmless on its face: executescript() itself is what is refused.
    "executescript_insert": lambda c: c.executescript("DELETE FROM quotations;"),
    "cursor_executescript": lambda c: c.cursor().executescript("SELECT 1;"),
    "sql_commit": _statement("COMMIT"),
    "sql_end": _statement("END"),
    "sql_rollback": _statement("ROLLBACK"),
    "sql_begin": _statement("BEGIN"),
    # The framework prepared this exact text itself: a cached statement must not slip through.
    "sql_begin_immediate": _statement("BEGIN IMMEDIATE"),
    "savepoint": _statement("SAVEPOINT s"),
    "release": _statement("RELEASE s"),
    "isolation_level_none": lambda c: setattr(c, "isolation_level", None),
}


@pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])
@pytest.mark.parametrize("attempt", sorted(ATTEMPTS))
def test_a1_a2_an_operation_cannot_end_or_open_a_transaction(erp: Path, attempt: str, preview: bool):
    before = _dump()
    with pytest.raises(framework.ErpWriteError):
        _run(ATTEMPTS[attempt], preview=preview)
    assert _dump() == before
    assert _count("idempotency") == 0


@pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])
@pytest.mark.parametrize("attempt", sorted(ATTEMPTS))
def test_a3_swallowing_the_refusal_does_not_commit_early(erp: Path, attempt: str, preview: bool):
    def apply(connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.DatabaseError):
            ATTEMPTS[attempt](connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute("UPDATE inventory SET on_hand = -1 WHERE product_id = 'P-CN-0401'")

    before = _dump()
    with pytest.raises(framework.IntegrityRejected) as caught:
        _run(apply, preview=preview)
    assert caught.value.check == "inventory"
    assert _dump() == before


@pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])
@pytest.mark.parametrize("attempt", sorted(ATTEMPTS))
def test_a_swallowed_refusal_fails_the_write_even_with_valid_data(erp: Path, attempt: str, preview: bool):
    def apply(connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.DatabaseError):
            ATTEMPTS[attempt](connection)

    before = _dump()
    with pytest.raises(framework.DatabaseFailure, match="refused"):
        _run(apply, preview=preview)
    assert _dump() == before
    assert _count("idempotency") == 0


@pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])
@pytest.mark.parametrize(
    "later",
    [
        ROW.replace("?", "'Q-LATER'"),
        # No implicit BEGIN precedes these two, only the guard stops them from autocommitting.
        "WITH n(id) AS (SELECT 'Q-LATER') INSERT INTO quotations (id, customer_id) SELECT id, 'C-1001' FROM n",
        "CREATE TABLE leftover (x)",
    ],
    ids=["insert", "with_insert", "ddl"],
)
def test_nothing_runs_after_a_conflict_clause_rolled_the_transaction_back(erp: Path, later: str, preview: bool):
    def apply(connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT OR ROLLBACK INTO quotations (id) VALUES ('Q-FIRST')")
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(later)

    before = _dump()
    with pytest.raises(framework.DatabaseFailure):
        _run(apply, preview=preview)
    assert _dump() == before


def test_a4_legitimate_operations_still_commit(erp: Path):
    writer = writes.MockErpWriter({})
    quotation = writer.create_quotation("k-create", **ORDER)["document_id"]
    writer.cancel_quotation("k-cancel", quotation_id=quotation)

    def apply(connection: sqlite3.Connection) -> None:
        sim_clock.schedule_event(
            connection, due_at=datetime(2027, 1, 1, tzinfo=UTC), type="stand_in", source={"kind": "test"}
        )

    _run(apply)
    assert _count("idempotency") == 3
    assert _count("scheduled_events") == 1
    with closing(db.connect_readonly()) as connection:
        status = connection.execute("SELECT status FROM quotations WHERE id = ?", (quotation,)).fetchone()
    assert status == ("cancelled",)


@pytest.fixture
def short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the lock tests fast; the configured timeout itself is not under test."""
    connect = db.connect_readwrite

    def impatient() -> sqlite3.Connection:
        connection = connect()
        connection.execute("PRAGMA busy_timeout = 50")
        return connection

    monkeypatch.setattr(db, "connect_readwrite", impatient)


def _create() -> dict[str, Any]:
    return writes.MockErpWriter({}).create_quotation("k-1", **ORDER)


def _hold(lock: str) -> sqlite3.Connection:
    """Another connection holding the write lock, or a read (shared) lock that only blocks COMMIT."""
    other = sqlite3.connect(db.database_path(), isolation_level=None)
    if lock == "write":
        other.execute("BEGIN IMMEDIATE")
    else:
        other.execute("BEGIN")
        other.execute("SELECT count(*) FROM quotations").fetchone()
    return other


def _assert_database_failure(caught: pytest.ExceptionInfo[writes.DatabaseFailure]) -> None:
    assert isinstance(caught.value, writes.ErpWriteError)
    others = (writes.IntegrityRejected, writes.IdempotencyConflict, writes.InjectedFailure)
    assert not isinstance(caught.value, others)
    assert isinstance(caught.value.__cause__, sqlite3.Error)


@pytest.mark.parametrize("lock", ["write", "read_at_commit"])
def test_a5_a6_lock_timeout_is_a_database_failure_and_the_retry_succeeds(erp: Path, short_timeout: None, lock: str):
    before, quotations = _dump(), _count("quotations")
    with closing(_hold(lock)), pytest.raises(writes.DatabaseFailure) as caught:
        _create()
    _assert_database_failure(caught)
    assert "locked" in str(caught.value.__cause__)
    assert _dump() == before
    assert _count("idempotency") == 0

    _create()  # A6: the lock is gone; same key, same content
    assert _count("quotations") == quotations + 1
    assert _count("idempotency") == 1


def test_a5_missing_database_is_a_database_failure(erp: Path):
    db.database_path().unlink()
    with pytest.raises(writes.DatabaseFailure) as caught:
        _create()
    _assert_database_failure(caught)
    assert not db.database_path().exists()


def test_a7_constraint_violations_keep_their_classification(erp: Path):
    before = _dump()
    with pytest.raises(framework.IntegrityRejected) as caught:
        _run(lambda c: c.execute(ROW, ("Q-FIRST",)))
    assert caught.value.check == "constraint"
    assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
    assert _dump() == before


def test_an_operation_that_closes_the_connection_leaves_nothing(erp: Path):
    before = _dump()
    with pytest.raises(framework.DatabaseFailure):
        _run(lambda c: c.close())
    assert _dump() == before


# The precondition of the limitation documented in write_framework: keep it out of ERP sources.
ROLLBACK_CLAUSE = re.compile(r"\b(?:OR|ON\s+CONFLICT)\s+ROLLBACK\b|\bRAISE\s*\(\s*ROLLBACK\b", re.IGNORECASE)
ERP_SOURCES = Path(framework.__file__).resolve().parents[1]


def _rollback_clauses(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.suffix.lower() in (".py", ".sql") and ROLLBACK_CLAUSE.search(path.read_text(encoding="utf-8"))
    )


def test_no_erp_source_uses_a_rollback_conflict_clause():
    assert ERP_SOURCES.name == "erp"
    assert (ERP_SOURCES / "mock" / "schema.sql").is_file()  # the scan looks at the real sources
    assert _rollback_clauses(ERP_SOURCES) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("op.py", 'connection.execute("INSERT OR ROLLBACK INTO quotations (id) VALUES (1)")'),
        ("op.py", 'connection.execute("""update or\n    rollback quotations set status = 1""")'),
        ("schema.sql", "CREATE TABLE t (id TEXT PRIMARY KEY On Conflict\tRollback);"),
        ("schema.sql", "CREATE TABLE t (id TEXT, UNIQUE (id) ON\nCONFLICT  ROLLBACK);"),
        ("schema.sql", "CREATE TRIGGER g BEFORE INSERT ON t BEGIN SELECT raise (\n  Rollback, 'no'); END;"),
    ],
)
def test_the_rollback_clause_scan_finds_a_planted_example(tmp_path: Path, name: str, text: str):
    (tmp_path / "mock").mkdir()
    (tmp_path / "mock" / name).write_text(text, encoding="utf-8")
    assert _rollback_clauses(tmp_path) == [f"mock/{name}"]
