"""XAIOS-96 tester checks, written from the spec: the guarded write connection."""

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
VIA = pytest.mark.parametrize("via", ["connection", "cursor", "subclass"])


class _SubCursor(db.GuardedCursor):
    pass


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


def _seed() -> int:
    with closing(db.connect_readwrite()) as c:
        c.execute(
            "INSERT INTO quotations (id, customer_id, status) VALUES ('Q-SEED', 'C-1001', 'seeded')"
        )
        c.commit()
        return c.execute("SELECT rowid FROM quotations WHERE id = 'Q-SEED'").fetchone()[
            0
        ]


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


def _or_rollback(connection: Any) -> None:
    with suppress(sqlite3.IntegrityError):
        connection.execute("INSERT OR ROLLBACK INTO quotations (id) VALUES ('Q-T')")


def _many(connection: Any, rows: Any, via: str) -> None:
    if via == "connection":
        connection.executemany(ROW, rows)
    elif via == "cursor":
        connection.cursor().executemany(ROW, rows)
    else:
        connection.cursor(_SubCursor).executemany(ROW, rows)


def _swallowing_gen(connection: Any) -> Iterator[tuple[str]]:
    connection.execute(ROW, ("Q-T",))
    _or_rollback(connection)
    yield ("Q-LEAK",)
    yield ("Q-LEAK2",)


class _Iterable:
    """Custom iterable with a lying __len__ whose __iter__ swallows a rollback."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def __len__(self) -> int:
        return 0

    def __iter__(self) -> Iterator[tuple[str]]:
        return _swallowing_gen(self.connection)


def _assert_clean_failure(
    apply: Callable[[Any], object],
    preview: bool,
    exc: type[Exception] = framework.DatabaseFailure,
):
    before = _dump()
    with pytest.raises(exc):
        _run(apply, preview=preview)
    assert _dump() == before
    assert _count("SELECT count(*) FROM idempotency") == _count_before_idempotency(
        before
    )


def _count_before_idempotency(before: list[str]) -> int:
    return 0


# AC: executemany expands first --------------------------------------------------------------


@MODES
@VIA
def test_generator_swallowing_a_rollback_fails_cleanly_and_retry_leaves_one_row(
    erp: Path, preview: bool, via: str
):
    _assert_clean_failure(lambda c: _many(c, _swallowing_gen(c), via), preview)
    _run(lambda c: _many(c, [("Q-T",)], via))
    assert _count("SELECT count(*) FROM quotations WHERE id LIKE 'Q-%'") == 1
    assert _count("SELECT count(*) FROM idempotency") == 1


ITERABLES: dict[str, Callable[[Any], Any]] = {
    "iter": lambda c: iter(_swallowing_gen(c)),
    "map": lambda c: map(tuple, _swallowing_gen(c)),
    "zip": lambda c: zip(_swallowing_gen(c), [1, 2, 3], strict=False),
    "custom_lying_len": _Iterable,
}


@MODES
@VIA
@pytest.mark.parametrize("name", sorted(ITERABLES))
def test_other_lazy_iterables_are_expanded_too(
    erp: Path, preview: bool, via: str, name: str
):
    def apply(c: Any) -> None:
        rows = ITERABLES[name](c)
        if name == "zip":
            rows = (
                (a[0],) for a, _ in rows
            )  # lazily wraps the zip; still swallows inside
        _many(c, rows, via)

    _assert_clean_failure(apply, preview)


@MODES
def test_swallowed_failure_in_a_generator_yielding_nothing_else_still_fails(
    erp: Path, preview: bool
):
    def rows(c: Any) -> Iterator[tuple[str]]:
        c.execute(ROW, ("Q-T",))
        _or_rollback(c)
        return
        yield

    _assert_clean_failure(lambda c: c.executemany(ROW, rows(c)), preview)


@MODES
def test_a_cursor_created_before_protection_is_guarded_during_it(
    erp: Path, monkeypatch: pytest.MonkeyPatch, preview: bool
):
    real = db.connect_readwrite
    early: list[Any] = []

    def connect() -> Any:
        connection = real()
        early.append(
            connection.cursor()
        )  # made before the framework protects the connection
        return connection

    monkeypatch.setattr(db, "connect_readwrite", connect)
    _assert_clean_failure(
        lambda c: early[0].executemany(ROW, _swallowing_gen(c)), preview
    )


@MODES
def test_nested_executemany_inside_a_parameter_generator(erp: Path, preview: bool):
    def apply(c: Any) -> None:
        def rows() -> Iterator[tuple[str]]:
            c.execute(ROW, ("Q-T",))
            _or_rollback(c)
            c.executemany(ROW, [("Q-INNER",)])  # prepared after the rollback: denied
            yield ("Q-LEAK",)

        c.executemany(ROW, rows())

    _assert_clean_failure(apply, preview)


@MODES
def test_the_operation_swallowing_the_failed_executemany_still_fails_the_write(
    erp: Path, preview: bool
):
    def apply(c: Any) -> None:
        with suppress(sqlite3.Error):
            c.executemany(ROW, _swallowing_gen(c))

    _assert_clean_failure(apply, preview)


def test_a_legitimate_generator_is_committed_in_execute_and_rolled_back_in_preview(
    erp: Path,
):
    def apply(c: Any) -> None:
        c.executemany(ROW, ((f"Q-{i}",) for i in range(3)))
        c.cursor().executemany(ROW, [("Q-C1",), ("Q-C2",)])

    before = _dump()
    _run(apply, preview=True)
    assert _dump() == before
    assert _count("SELECT count(*) FROM idempotency") == 0
    _run(apply)
    assert _count("SELECT count(*) FROM quotations WHERE id LIKE 'Q-%'") == 5
    assert _count("SELECT count(*) FROM idempotency") == 1


@MODES
@VIA
def test_a_generator_exception_reaches_the_operation_unchanged_and_nothing_is_written(
    erp: Path, preview: bool, via: str
):
    seen: list[BaseException] = []

    def rows() -> Iterator[tuple[str]]:
        yield ("Q-A",)
        raise ValueError("boom")

    def apply(c: Any) -> None:
        try:
            _many(c, rows(), via)
        except ValueError as exc:
            seen.append(exc)
            raise

    before = _dump()
    with pytest.raises(ValueError, match="boom"):
        _run(apply, preview=preview)
    assert type(seen[0]) is ValueError
    assert _dump() == before
    assert _count("SELECT count(*) FROM idempotency") == 0


def test_a_lying_len_that_raises_propagates_unchanged(erp: Path):
    class Bad:
        def __len__(self) -> int:
            raise ValueError("len")

        def __iter__(self) -> Iterator[tuple[str]]:
            yield ("Q-A",)

    before = _dump()
    with pytest.raises(ValueError, match="len"):
        _run(lambda c: c.executemany(ROW, Bad()))
    assert _dump() == before


# AC: blobopen refused ---------------------------------------------------------------------------

BLOB_CALLS: dict[str, Callable[[Any, int], Any]] = {
    "positional_rw": lambda c, r: c.blobopen("quotations", "status", r),
    "positional_ro": lambda c, r: c.blobopen("quotations", "status", r, readonly=True),
    "keyword": lambda c, r: c.blobopen(
        table="quotations", column="status", row=r, readonly=True, name="main"
    ),
    "keyword_rw": lambda c, r: c.blobopen(
        table="quotations", column="status", row=r, readonly=False
    ),
}


def _row_with_blob(c: Any) -> int:
    """A row that blobopen() could open if it were not refused."""
    return c.execute(
        "INSERT INTO quotations (id, customer_id, status) VALUES ('Q-T', 'C-1001', 'draft')"
    ).lastrowid


@MODES
@pytest.mark.parametrize("call", sorted(BLOB_CALLS))
def test_blobopen_raises_database_error_and_fails_the_write(
    erp: Path, preview: bool, call: str
):
    def apply(c: Any) -> None:
        rid = _row_with_blob(c)
        with pytest.raises(sqlite3.DatabaseError, match="not allowed"):
            BLOB_CALLS[call](c, rid)
        raise sqlite3.DatabaseError("propagate")

    _assert_clean_failure(apply, preview)


@MODES
@pytest.mark.parametrize("call", sorted(BLOB_CALLS))
def test_a_swallowed_blobopen_refusal_still_fails_the_write(
    erp: Path, preview: bool, call: str
):
    def apply(c: Any) -> None:
        rid = _row_with_blob(c)
        with suppress(sqlite3.Error):
            BLOB_CALLS[call](c, rid)

    _assert_clean_failure(apply, preview)


# AC: cursor factories ----------------------------------------------------------------------------


class _Foreign(sqlite3.Cursor):
    pass


@MODES
@pytest.mark.parametrize(
    "factory",
    [sqlite3.Cursor, _Foreign, lambda conn: sqlite3.Cursor(conn)],
    # Fixed ids: a lambda's str() holds its memory address, which differs between
    # pytest-xdist workers and makes collection fail in CI.
    ids=["sqlite3_cursor", "foreign_subclass", "lambda_factory"],
)
def test_a_foreign_cursor_factory_is_refused_and_recorded(
    erp: Path, preview: bool, factory: Any
):
    def apply(c: Any) -> None:
        with pytest.raises(sqlite3.DatabaseError):
            c.cursor(factory)
        with suppress(sqlite3.Error):
            c.cursor(factory)

    _assert_clean_failure(apply, preview)


@MODES
def test_the_guarded_cursor_and_its_subclasses_are_accepted_as_factories(
    erp: Path, preview: bool
):
    def apply(c: Any) -> None:
        assert isinstance(c.cursor(db.GuardedCursor), db.GuardedCursor)
        assert isinstance(c.cursor(_SubCursor), _SubCursor)
        c.cursor(_SubCursor).executemany(ROW, [("Q-T",)])

    before = _dump()
    _run(apply, preview=preview)
    assert (_dump() == before) is preview


def test_execute_and_cursor_return_guarded_cursors(erp: Path):
    with closing(db.connect_readwrite()) as c:
        assert isinstance(c.cursor(), db.GuardedCursor)
        assert isinstance(c.execute("SELECT 1"), db.GuardedCursor)
        assert isinstance(
            c.executemany(
                "INSERT INTO quotations (id, customer_id) VALUES (?, 'C-1001')",
                [("Q-G",)],
            ),
            db.GuardedCursor,
        )


# AC: behaviour unchanged outside protection ------------------------------------------------------


def test_outside_protection_everything_is_plain_sqlite3(erp: Path):
    rid = _seed()
    with closing(db.connect_readwrite()) as c:
        assert isinstance(c, sqlite3.Connection) and c.protected is False
        assert c.execute("PRAGMA foreign_keys").fetchone() == (1,)
        lazy: list[int] = []

        def rows() -> Iterator[tuple[str]]:
            for i in range(3):
                lazy.append(i)
                assert _count_rows(c) == i  # rows appear one by one: not expanded first
                yield (f"Q-L{i}",)

        c.executemany(ROW, rows())
        assert lazy == [0, 1, 2]
        c.commit()
        with c.blobopen("quotations", "status", rid, readonly=True) as blob:
            assert blob.read() is not None
        with c.blobopen("quotations", "status", rid) as blob:
            assert len(blob) >= 0
        assert isinstance(c.cursor(sqlite3.Cursor), sqlite3.Cursor)
        assert not isinstance(c.cursor(sqlite3.Cursor), db.GuardedCursor)
        c.rollback()
        c.commit()
        c.execute("COMMIT") if c.in_transaction else None


def _count_rows(c: Any) -> int:
    return c.execute("SELECT count(*) FROM quotations WHERE id LIKE 'Q-L%'").fetchone()[
        0
    ]


def test_read_connections_are_unaffected(erp: Path):
    with closing(db.connect_readonly()) as c:
        assert type(c) is sqlite3.Connection
        assert not isinstance(c.cursor(), db.GuardedCursor)
        with pytest.raises(sqlite3.OperationalError):
            c.execute(ROW, ("Q-X",))


def test_the_connection_is_usable_after_execute_and_plain_use_after_unprotect(
    erp: Path,
):
    rid = _seed()
    with closing(db.connect_readwrite()) as c:
        refused: list[int] = []
        c.protect(refused)
        assert c.protected
        with pytest.raises(sqlite3.DatabaseError):
            c.blobopen("quotations", "status", rid)
        assert refused
        c.set_authorizer(None)
        assert not c.protected
        c.blobopen("quotations", "status", rid, readonly=True).close()
        c.cursor(sqlite3.Cursor)


def test_nested_protect_the_latest_list_receives_refusals_and_authorizer_none_ends_all(
    erp: Path,
):
    rid = _seed()
    with closing(db.connect_readwrite()) as c:
        first: list[int] = []
        second: list[int] = []
        c.protect(first)
        c.protect(second)
        with pytest.raises(sqlite3.DatabaseError):
            c.blobopen("quotations", "status", rid)
        assert second and not first
        c.set_authorizer(None)
        assert not c.protected
        c.blobopen("quotations", "status", rid, readonly=True).close()


def test_installing_another_authorizer_does_not_end_protection(erp: Path):
    with closing(db.connect_readwrite()) as c:
        c.protect([])
        c.set_authorizer(lambda *a: sqlite3.SQLITE_OK)
        assert c.protected
        with pytest.raises(sqlite3.DatabaseError):
            c.blobopen("quotations", "status", 1)


# AC: protection state on every exit ---------------------------------------------------------------


@pytest.fixture
def seen(erp: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    real = db.connect_readwrite
    connections: list[Any] = []

    def connect() -> Any:
        connection = real()
        connections.append(connection)
        return connection

    monkeypatch.setattr(db, "connect_readwrite", connect)
    return connections


def _starve_inventory(c: Any) -> None:
    c.execute("UPDATE inventory SET on_hand = -1")


@MODES
@pytest.mark.parametrize(
    "apply,exc",
    [
        (lambda c: None, None),
        (lambda c: (_ for _ in ()).throw(RuntimeError("x")), RuntimeError),
        (lambda c: c.commit(), framework.DatabaseFailure),
        (_starve_inventory, framework.IntegrityRejected),
    ],
    ids=["ok", "apply_raises", "refusal", "self_check_fails"],
)
def test_protection_is_off_after_every_exit_and_the_connection_closed(
    seen: list[Any],
    preview: bool,
    apply: Callable[[Any], object],
    exc: type[Exception] | None,
):
    before = _dump()
    if exc is None:
        _run(apply, preview=preview)
    else:
        with pytest.raises(exc):
            _run(apply, preview=preview)
    assert seen[-1].protected is False
    with pytest.raises(sqlite3.ProgrammingError):
        seen[-1].execute("SELECT 1")
    if exc is not None or preview:
        assert _dump() == before
        assert _count("SELECT count(*) FROM idempotency") == 0


def test_replay_path_never_protects_and_does_not_run_the_operation(seen: list[Any]):
    _run(lambda c: None)
    calls: list[int] = []
    result = _run(lambda c: calls.append(1))
    assert result == {"document_id": "Q-T"} and not calls
    assert seen[-1].protected is False


def test_framework_statements_after_the_operation_are_not_blocked(erp: Path):
    # self-check, INSERT INTO idempotency and COMMIT all ran: the record is there.
    _run(lambda c: c.executemany(ROW, [("Q-T",)]))
    assert _count("SELECT count(*) FROM idempotency WHERE key = 'k-t'") == 1


# AC: fail closed -----------------------------------------------------------------------------------


@MODES
def test_a_plain_sqlite_connection_fails_closed_without_calling_apply(
    erp: Path, monkeypatch: pytest.MonkeyPatch, preview: bool
):
    path = db.database_path()
    monkeypatch.setattr(db, "connect_readwrite", lambda: sqlite3.connect(path))
    called: list[int] = []
    before = _dump()
    raw = path.read_bytes()
    with pytest.raises(framework.DatabaseFailure):
        _run(lambda c: called.append(1) or c.execute(ROW, ("Q-T",)), preview=preview)
    assert not called
    assert _dump() == before and path.read_bytes() == raw
    assert _count("SELECT count(*) FROM idempotency") == 0


# Probe of paths outside the stated scope (iterdump, backup, create_function, ...) is reported, not asserted.
