"""XAIOS-90 tester checks, written from the spec (A1-A7 and the swallowed-refusal requirement)."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, writes
from aios.adapters.erp.mock import write_framework as framework
from aios.common import context
from aios.tools import demo

ORDER = {
    "case_id": "CASE-T",
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 2}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}
ROW = "INSERT INTO quotations (id, customer_id) VALUES (?, 'C-1001')"
MODES = pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])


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


def _run(apply: Callable[[sqlite3.Connection], object], **options: Any) -> dict[str, Any]:
    def operation(connection: sqlite3.Connection) -> dict[str, Any]:
        connection.execute(ROW, ("Q-T",))
        apply(connection)
        return {"document_id": "Q-T"}

    return framework.execute("stand_in", "k-t", {"n": 1}, operation, **options)


def _or_rollback(connection: sqlite3.Connection) -> None:
    with suppress(sqlite3.IntegrityError):
        connection.execute("INSERT OR ROLLBACK INTO quotations (id) VALUES ('Q-T')")


OTHER_ROUTES: dict[str, Callable[[sqlite3.Connection], object]] = {
    "autocommit_true": lambda c: setattr(c, "autocommit", True),
    "cursor_connection_commit": lambda c: c.cursor().connection.commit(),
    "cursor_connection_rollback": lambda c: c.execute("SELECT 1").connection.rollback(),
    "commented_commit": lambda c: c.execute("/* x */ commit transaction"),
    "executemany_commit": lambda c: c.executemany("COMMIT", [()]),
    "multi_statement": lambda c: c.execute("COMMIT; SELECT 1"),
    "rollback_to": lambda c: c.execute("ROLLBACK TO s"),
    "with_block_that_raises": lambda c: _raise_inside_with(c),
}


# Connection.autocommit exists from Python 3.12; below that there is no such route.
NEEDS_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="Connection.autocommit is new in Python 3.12")
ROUTES = [pytest.param(name, marks=[NEEDS_312] if name == "autocommit_true" else []) for name in sorted(OTHER_ROUTES)]


def _raise_inside_with(connection: sqlite3.Connection) -> None:
    with connection:
        raise ValueError("body failed")


@MODES
@pytest.mark.parametrize("swallow", [False, True], ids=["raised", "swallowed"])
@pytest.mark.parametrize("route", ROUTES)
def test_other_routes_to_end_the_transaction_fail_the_write(erp: Path, route: str, swallow: bool, preview: bool):
    def apply(connection: sqlite3.Connection) -> None:
        if swallow:
            with suppress(sqlite3.Error, ValueError):
                OTHER_ROUTES[route](connection)
        else:
            OTHER_ROUTES[route](connection)

    before = _dump()
    with pytest.raises(framework.ErpWriteError):
        _run(apply, preview=preview)
    assert _dump() == before


@MODES
def test_a_swallowed_refusal_leaves_the_key_free_for_a_clean_retry(erp: Path, preview: bool):
    def apply(connection: sqlite3.Connection) -> None:
        with suppress(sqlite3.Error):
            connection.commit()

    before = _dump()
    with pytest.raises(framework.DatabaseFailure):
        _run(apply, preview=preview)
    assert _dump() == before
    assert _run(lambda c: None) == {"document_id": "Q-T"}


def test_replay_returns_the_stored_result_without_running_the_operation(erp: Path):
    first = _run(lambda c: None)
    after = _dump()
    assert _run(lambda c: c.commit()) == first
    assert _dump() == after


def test_preview_of_a_recorded_key_still_runs_guarded(erp: Path):
    _run(lambda c: None)
    after = _dump()
    with pytest.raises(framework.ErpWriteError):
        framework.execute("stand_in", "k-t", {"n": 1}, lambda c: c.commit() or {}, preview=True)
    assert _dump() == after


@MODES
def test_a_nested_write_cannot_slip_in_while_one_is_running(erp: Path, monkeypatch: pytest.MonkeyPatch, preview: bool):
    connect = db.connect_readwrite

    def impatient() -> sqlite3.Connection:
        connection = connect()
        connection.execute("PRAGMA busy_timeout = 50")
        return connection

    monkeypatch.setattr(db, "connect_readwrite", impatient)

    def apply(connection: sqlite3.Connection) -> None:
        framework.execute("inner", "k-inner", {}, lambda inner: {})

    before = _dump()
    with pytest.raises(framework.DatabaseFailure):
        _run(apply, preview=preview)
    assert _dump() == before


@MODES
def test_a5_a_corrupt_database_file_is_a_database_failure(erp: Path, preview: bool):
    garbage = b"not a database " * 100
    db.database_path().write_bytes(garbage)
    with pytest.raises(writes.DatabaseFailure) as caught:
        writes.MockErpWriter({}).create_quotation("k-t", preview=preview, **ORDER)
    assert isinstance(caught.value.__cause__, sqlite3.DatabaseError)
    assert db.database_path().read_bytes() == garbage


def test_a6_after_a_lock_timeout_the_retry_and_its_replay_give_one_row(erp: Path, monkeypatch: pytest.MonkeyPatch):
    connect = db.connect_readwrite

    def impatient() -> sqlite3.Connection:
        connection = connect()
        connection.execute("PRAGMA busy_timeout = 50")
        return connection

    monkeypatch.setattr(db, "connect_readwrite", impatient)
    writer = writes.MockErpWriter({})
    before = _dump()
    with closing(sqlite3.connect(db.database_path(), isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(writes.DatabaseFailure):
            writer.create_quotation("k-t", **ORDER)
    assert _dump() == before
    first = writer.create_quotation("k-t", **ORDER)
    assert writer.create_quotation("k-t", **ORDER) == first
    with closing(db.connect_readonly()) as connection:
        rows = connection.execute("SELECT count(*) FROM quotations WHERE case_id = 'CASE-T'").fetchone()
    assert rows == (1,)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO quotations (id) VALUES ('Q-T')",
        "INSERT INTO quotations (id, customer_id) VALUES ('Q-OTHER', 'C-NOPE')",
        "INSERT OR ROLLBACK INTO quotations (id) VALUES ('Q-T')",
    ],
    ids=["primary_key", "foreign_key", "or_rollback"],
)
def test_a7_a_constraint_violation_is_integrity_rejected(erp: Path, sql: str):
    before = _dump()
    with pytest.raises(framework.IntegrityRejected) as caught:
        _run(lambda c: c.execute(sql))
    assert caught.value.check == "constraint"
    assert _dump() == before


# Accepted limitation (XAIOS-96): after a caught OR ROLLBACK, writes that SQLite's authorizer is not asked about again
# run in autocommit mode. The call fails, but the data stays, in preview too.


def _executemany_generator(connection: sqlite3.Connection) -> None:
    def rows() -> Iterator[tuple[str]]:
        _or_rollback(connection)
        yield ("Q-LEAK",)

    connection.executemany(ROW, rows())


def _blob_write(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE quotations SET status = 'issued' WHERE id = 'Q-SEED'")
    rowid = connection.execute("SELECT rowid FROM quotations WHERE id = 'Q-SEED'").fetchone()[0]
    _or_rollback(connection)
    with connection.blobopen("quotations", "status", rowid) as blob:
        blob.write(b"LEAKED")


@MODES
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Accepted limitation tracked in XAIOS-96: a write after a caught OR ROLLBACK escapes the transaction",
)
@pytest.mark.parametrize("route", [_executemany_generator, _blob_write], ids=["executemany", "blobopen"])
def test_nothing_is_left_when_a_write_follows_a_caught_or_rollback(erp: Path, route, preview: bool):
    with closing(sqlite3.connect(db.database_path())) as connection:
        connection.execute("INSERT INTO quotations (id, customer_id, status) VALUES ('Q-SEED', 'C-1001', 'seeded')")
        connection.commit()
    before = _dump()
    with pytest.raises(framework.ErpWriteError):
        _run(route, preview=preview)
    assert _dump() == before
