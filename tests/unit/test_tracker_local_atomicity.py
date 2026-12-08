"""Deterministic atomicity and strict change-stream checks for the local adapter (XAIOS-54).

Racing two processes rarely hits the gap between a check and its write, so these tests force
the interleaving: the first writer is paused right after it has read the ``items`` table, and a
competing writer is started at that moment. With an atomic check-and-write the competitor is
held back by the database lock; otherwise it gets through and the assertions fail.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from aios.adapters.tracker import local
from aios.adapters.tracker.base import Change
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.errors import ToolError

TENANT = "demo-tw-mfg"
# How long the paused writer waits for the competitor. Must stay well below the adapter's lock
# timeout; a competitor that is not locked out needs only milliseconds.
PAUSE_SECONDS = 2.0


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LocalTrackerAdapter]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield LocalTrackerAdapter()
    context._reset_for_tests()


def _outcome(call: Callable[[], object]) -> object:
    try:
        return call()
    except ToolError as exc:
        return exc.code


def _interleave(
    monkeypatch: pytest.MonkeyPatch, first: Callable[[], object], second: Callable[[], object]
) -> tuple[object, object]:
    """Run ``second`` while ``first`` sits between its first read of ``items`` and its write."""
    first_thread = threading.get_ident()
    results: list[object] = []
    competitor = threading.Thread(target=lambda: results.append(_outcome(second)))
    real_connect = sqlite3.connect

    class Rows:
        def __init__(self, rows: list) -> None:
            self._rows = rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    class PausingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            cursor = super().execute(sql, *args)
            reads_items = sql.lstrip().upper().startswith("SELECT") and "FROM items" in sql
            if not reads_items or threading.get_ident() != first_thread or competitor.ident is not None:
                return cursor
            rows = Rows(cursor.fetchall())  # exhaust the statement so it holds no lock of its own
            competitor.start()
            competitor.join(PAUSE_SECONDS)
            return rows

    monkeypatch.setattr(
        local.sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=PausingConnection, **k)
    )
    mine = _outcome(first)
    assert competitor.ident is not None, "the first writer never read the items table"
    competitor.join(30)
    assert not competitor.is_alive()
    return mine, results[0]


@pytest.mark.parametrize("write", ["update", "transition", "set_facts"])
def test_version_check_and_write_are_atomic(adapter, monkeypatch, write):
    case_id = adapter.create("case", {"title": "t"}, "k").item["id"]
    cursor = adapter.changes_since(None).cursor

    def call(name: str) -> Callable[[], object]:
        other = LocalTrackerAdapter()
        return {
            "update": lambda: other.update(case_id, {"title": name}, 1),
            "transition": lambda: other.transition(case_id, name, 1),
            "set_facts": lambda: other.set_facts(case_id, {"by": name}, 1),
        }[write]

    first, second = _interleave(monkeypatch, call("first"), call("second"))

    assert isinstance(first, dict), first
    assert second == "CONFLICT"
    assert adapter.get(case_id) == first
    assert first["version"] == 2
    assert adapter.changes_since(cursor).changes == [Change(case_id, case_id)]


def test_idempotency_check_and_insert_are_atomic(adapter, monkeypatch):
    one, two = LocalTrackerAdapter(), LocalTrackerAdapter()
    first, second = _interleave(
        monkeypatch,
        lambda: one.create("case", {"title": "first"}, "K"),
        lambda: two.create("case", {"title": "second"}, "K"),
    )

    assert (first.created, second.created) == (True, False)
    assert second.item == first.item
    assert adapter.search() == [first.item]
    assert adapter.changes_since(None).changes == [Change(first.item["id"], first.item["id"])]


@pytest.mark.parametrize("write", ["create", "update", "transition", "set_facts", "comment"])
def test_a_commit_that_cannot_happen_leaves_nothing_behind(adapter, tmp_path, monkeypatch, write):
    case_id = adapter.create("case", {"title": "t"}, "k").item["id"]
    before = (adapter.search(), adapter.get_comments(case_id), adapter.changes_since(None))
    monkeypatch.setattr(local, "BUSY_TIMEOUT_SECONDS", 0.1)
    calls = {
        "create": lambda: adapter.create("case", {}, "k2"),
        "update": lambda: adapter.update(case_id, {"title": "u"}, 1),
        "transition": lambda: adapter.transition(case_id, "on_hold", 1),
        "set_facts": lambda: adapter.set_facts(case_id, {"a": 1}, 1),
        "comment": lambda: adapter.comment(case_id, "hi", author="human:cfo"),
    }
    reader = sqlite3.connect(tmp_path / TENANT / "tracker.sqlite", isolation_level=None)
    try:
        # An open read transaction lets the writes run but blocks the COMMIT.
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM items").fetchall()
        with pytest.raises(ToolError) as caught:
            calls[write]()
    finally:
        reader.close()
    assert caught.value.code == "TRACKER_UNAVAILABLE"
    assert (adapter.search(), adapter.get_comments(case_id), adapter.changes_since(None)) == before


def test_repeated_create_and_stale_writes_add_no_change(adapter):
    """Stricter than the shared tests, which must allow a timestamp cursor to repeat itself."""
    case_id = adapter.create("case", {"title": "t"}, "k").item["id"]
    adapter.update(case_id, {"title": "u"}, 1)
    cursor = adapter.changes_since(None).cursor

    assert adapter.create("case", {"title": "again"}, "k").created is False
    for call in (
        lambda: adapter.update(case_id, {"title": "lost"}, 1),
        lambda: adapter.transition(case_id, "on_hold", 1),
        lambda: adapter.set_facts(case_id, {"lost": True}, 1),
    ):
        assert _outcome(call) == "CONFLICT"

    after = adapter.changes_since(cursor)
    assert (after.changes, after.cursor) == ([], cursor)


def test_change_stream_lists_every_write_in_write_order(adapter):
    cursor = adapter.changes_since(None).cursor
    case = adapter.create("case", {"title": "t"}, "c").item["id"]
    step = adapter.create("step", {"case_id": case}, "s").item["id"]
    adapter.update(case, {"title": "u"}, 1)
    adapter.transition(step, "in_progress", 1)
    adapter.set_facts(case, {"a": 1}, 2)

    result = adapter.changes_since(cursor)
    of_case, of_step = Change(case, case), Change(step, case)
    assert result.changes == [of_case, of_step, of_case, of_step, of_case]

    adapter.transition(step, "done", 2)
    assert adapter.changes_since(result.cursor).changes == [of_step]
