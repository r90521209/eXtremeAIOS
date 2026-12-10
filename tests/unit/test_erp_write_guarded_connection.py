"""XAIOS-96: the guarded write connection closes the executemany() and blobopen() escapes."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from aios.adapters.erp.mock import write_framework as framework
from aios.common import context
from aios.tools import demo

ROW = "INSERT INTO quotations (id, customer_id) VALUES (?, 'C-1001')"
MODES = pytest.mark.parametrize("preview", [False, True], ids=["execute", "preview"])
ROUTES = pytest.mark.parametrize(
    "via_cursor", [False, True], ids=["connection", "cursor"]
)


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


def _count(sql: str) -> int:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(sql).fetchone()[0]


def _run(
    apply: Callable[[Any], object], *, key: str = "k-t", **options: Any
) -> dict[str, Any]:
    def operation(connection: Any) -> dict[str, Any]:
        apply(connection)
        return {"document_id": "Q-T"}

    return framework.execute("stand_in", key, {"n": 1}, operation, **options)


def _or_rollback(connection: sqlite3.Connection) -> None:
    with suppress(sqlite3.IntegrityError):
        connection.execute("INSERT OR ROLLBACK INTO quotations (id) VALUES ('Q-T')")


def _many(connection: Any, rows: Any, via_cursor: bool) -> None:
    (connection.cursor() if via_cursor else connection).executemany(ROW, rows)


def _swallowing_rows(connection: Any) -> Iterator[tuple[str]]:
    connection.execute(ROW, ("Q-T",))
    _or_rollback(connection)
    yield ("Q-LEAK",)


@MODES
@ROUTES
def test_executemany_expands_before_running_so_a_swallowed_rollback_fails_the_write(
    erp: Path, preview: bool, via_cursor: bool
):
    before = _dump()
    with pytest.raises(framework.DatabaseFailure):
        _run(lambda c: _many(c, _swallowing_rows(c), via_cursor), preview=preview)
    assert _dump() == before
    assert _count("SELECT count(*) FROM idempotency") == 0
    _run(lambda c: _many(c, [("Q-T",)], via_cursor))  # the retry with the same key
    assert _count("SELECT count(*) FROM quotations WHERE id LIKE 'Q-%'") == 1


@MODES
@ROUTES
def test_a_legitimate_executemany_still_works(
    erp: Path, preview: bool, via_cursor: bool
):
    def rows() -> Iterator[tuple[str]]:
        yield from (("Q-A",), ("Q-B",), ("Q-C",))

    _run(lambda c: _many(c, rows(), via_cursor), preview=preview)
    assert _count(
        "SELECT count(*) FROM quotations WHERE id IN ('Q-A','Q-B','Q-C')"
    ) == (0 if preview else 3)


@MODES
@ROUTES
def test_an_error_raised_by_the_parameter_generator_reaches_the_operation_unchanged(
    erp: Path, preview: bool, via_cursor: bool
):
    seen: list[BaseException] = []

    def rows() -> Iterator[tuple[str]]:
        yield ("Q-A",)
        raise ValueError("boom")

    def apply(connection: Any) -> None:
        try:
            _many(connection, rows(), via_cursor)
        except ValueError as exc:
            seen.append(exc)
        assert _rows_visible(connection) == 0  # nothing was written before the error

    _run(apply, preview=preview)
    assert [str(e) for e in seen] == ["boom"]


def _rows_visible(connection: Any) -> int:
    return connection.execute(
        "SELECT count(*) FROM quotations WHERE id = 'Q-A'"
    ).fetchone()[0]


def _blob(connection: Any, readonly: bool) -> Any:
    connection.execute(ROW, ("Q-B",))
    connection.execute("UPDATE quotations SET status = 'seeded' WHERE id = 'Q-B'")
    rowid = connection.execute(
        "SELECT rowid FROM quotations WHERE id = 'Q-B'"
    ).fetchone()[0]
    return connection.blobopen("quotations", "status", rowid, readonly=readonly)


@MODES
@pytest.mark.parametrize("readonly", [True, False], ids=["readonly", "writable"])
def test_blobopen_is_refused_while_protected(erp: Path, preview: bool, readonly: bool):
    before = _dump()
    with pytest.raises(framework.DatabaseFailure) as caught:
        _run(lambda c: _blob(c, readonly), preview=preview)
    assert isinstance(caught.value.__cause__, sqlite3.DatabaseError)
    assert _dump() == before


@MODES
@pytest.mark.parametrize("readonly", [True, False], ids=["readonly", "writable"])
def test_a_swallowed_blobopen_refusal_still_fails_the_write(
    erp: Path, preview: bool, readonly: bool
):
    before = _dump()
    got: list[Any] = []

    def apply(connection: Any) -> None:
        with suppress(sqlite3.DatabaseError):
            got.append(_blob(connection, readonly))

    with pytest.raises(framework.DatabaseFailure):
        _run(apply, preview=preview)
    assert got == []
    assert _dump() == before


class _OtherCursor(sqlite3.Cursor):
    pass


class _SubGuarded(db.GuardedCursor):
    pass


@MODES
@pytest.mark.parametrize(
    "factory",
    [_OtherCursor, sqlite3.Cursor, lambda c: sqlite3.Cursor(c)],
    ids=["subclass", "plain", "callable"],
)
def test_a_foreign_cursor_factory_is_refused_while_protected(
    erp: Path, preview: bool, factory: Any
):
    before = _dump()
    with pytest.raises(framework.DatabaseFailure) as caught:
        _run(lambda c: c.cursor(factory))
    assert isinstance(caught.value.__cause__, sqlite3.DatabaseError)
    assert _dump() == before
    with pytest.raises(
        framework.DatabaseFailure
    ):  # swallowing the refusal does not help
        _run(lambda c: _swallow_cursor(c, factory), preview=preview)
    assert _dump() == before


def _swallow_cursor(connection: Any, factory: Any) -> None:
    with suppress(sqlite3.DatabaseError):
        connection.cursor(factory)


@MODES
def test_the_guarded_cursor_class_and_its_subclasses_are_accepted_as_factories(
    erp: Path, preview: bool
):
    kinds: list[type] = []

    def apply(connection: Any) -> None:
        for factory in (db.GuardedCursor, _SubGuarded):
            cursor = connection.cursor(factory)
            cursor.executemany(ROW, [("Q-A",)])
            kinds.append(type(cursor))
            connection.execute("DELETE FROM quotations WHERE id = 'Q-A'")

    _run(apply, preview=preview)
    assert kinds == [db.GuardedCursor, _SubGuarded]


def test_outside_the_protected_period_the_connection_behaves_like_sqlite3(erp: Path):
    with closing(db.connect_readwrite()) as connection:
        assert isinstance(connection, db.GuardedConnection)
        assert not connection.protected
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(ROW, ("Q-OUT",))
        connection.execute("UPDATE quotations SET status = 'seeded' WHERE id = 'Q-OUT'")
        rowid = connection.execute(
            "SELECT rowid FROM quotations WHERE id = 'Q-OUT'"
        ).fetchone()[0]
        with connection.blobopen("quotations", "status", rowid, readonly=True) as blob:
            assert isinstance(blob.read(), bytes)
        connection.cursor(_OtherCursor).executemany(ROW, iter([("Q-O1",), ("Q-O2",)]))
        assert type(connection.cursor()) is db.GuardedCursor
        connection.execute("ROLLBACK")
        assert not connection.in_transaction
    assert _count("SELECT count(*) FROM quotations WHERE id LIKE 'Q-O%'") == 0
    with closing(db.connect_readwrite()) as connection:
        connection.executemany(ROW, iter([("Q-O1",), ("Q-O2",)]))
        connection.commit()
    assert _count("SELECT count(*) FROM quotations WHERE id LIKE 'Q-O%'") == 2


def test_protection_ends_together_with_the_authorizer(erp: Path):
    with closing(db.connect_readwrite()) as connection:
        refused = framework._guard_transaction(connection)
        assert connection.protected
        connection.set_authorizer(None)
        assert not connection.protected
        assert refused == []


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    connections: list[Any] = []
    connect = db.connect_readwrite

    def wrapper() -> Any:
        connection = connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(db, "connect_readwrite", wrapper)
    return connections


@pytest.mark.parametrize("path", ["normal", "raises", "preview", "replay"])
def test_protection_is_off_on_every_exit_path(
    erp: Path, monkeypatch: pytest.MonkeyPatch, path: str
):
    connections = _capture(monkeypatch)
    inside: list[bool] = []

    def apply(connection: Any) -> dict[str, Any]:
        inside.append(connection.protected)
        connection.execute(ROW, ("Q-T",))
        if path == "raises":
            raise ValueError("operation failed")
        return {"document_id": "Q-T"}

    def call(**options: Any) -> dict[str, Any]:
        return framework.execute("stand_in", "k-x", {"n": 1}, apply, **options)

    if path == "raises":
        with pytest.raises(ValueError):
            call()
    elif path == "preview":
        call(preview=True)
    elif path == "replay":
        first = call()
        assert call() == first
    else:
        call()
    assert inside[0] is True
    assert len(connections) == (2 if path == "replay" else 1)
    for connection in connections:
        assert not connection.protected
        with pytest.raises(sqlite3.ProgrammingError):  # closed after execute()
            connection.execute("SELECT 1")
    if path == "normal" or path == "replay":
        assert (
            _count("SELECT count(*) FROM idempotency WHERE key = 'k-x'") == 1
        )  # not blocked after protection
    assert len(inside) == 1  # the replay never reaches apply


def test_a_plain_sqlite_connection_fails_closed(
    erp: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        db, "connect_readwrite", lambda: sqlite3.connect(db.database_path())
    )
    before = _dump()
    called: list[bool] = []
    with pytest.raises(framework.DatabaseFailure):
        _run(lambda c: called.append(True))
    assert called == []
    assert _dump() == before
