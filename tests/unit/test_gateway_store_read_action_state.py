"""``read_action_state``: the tracker server's read-only lookup of the gateway store (XAIOS-123, D37).

A store that does not exist, an unknown action and a file that is no store all raise, and the
lookup never creates a file, a directory or a table (the tracker server must not create the
gateway's store). The callers treat a raised error as "unverified".
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from aios.common import context
from aios.gateway.store import (
    DB_NAME,
    ActionStore,
    UnknownActionRequest,
    read_action_state,
)
from test_gateway_store import _reach


@pytest.fixture(autouse=True)
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def test_missing_store_is_unknown_and_nothing_is_created(data_root: Path) -> None:
    with pytest.raises(UnknownActionRequest):
        read_action_state("A1")
    assert list(data_root.iterdir()) == []


@pytest.mark.parametrize("state", ["simulated", "approved", "verified", "denied"])
def test_returns_the_stored_state(state: str) -> None:
    store = ActionStore()
    _reach(store, state)
    assert read_action_state("A1") == state


def test_unknown_action_is_unknown(data_root: Path) -> None:
    _reach(ActionStore(), "verified")
    before = (data_root / "t-test" / "gateway" / DB_NAME).read_bytes()
    with pytest.raises(UnknownActionRequest):
        read_action_state("A2")
    assert (data_root / "t-test" / "gateway" / DB_NAME).read_bytes() == before


def test_a_file_that_is_no_store_raises_and_is_not_changed(data_root: Path) -> None:
    path = data_root / "t-test" / "gateway" / DB_NAME
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        read_action_state("A1")
    assert path.read_bytes() == b"not a database"


def test_an_empty_database_file_gets_no_table(data_root: Path) -> None:
    path = data_root / "t-test" / "gateway" / DB_NAME
    path.parent.mkdir(parents=True)
    sqlite3.connect(path).close()
    with pytest.raises(sqlite3.DatabaseError):
        read_action_state("A1")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
