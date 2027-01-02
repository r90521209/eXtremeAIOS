"""XAIOS-357: a read does not fail because another process has just rolled a transaction back."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_tools
from aios.adapters.tracker.local import DB_FILENAME, LocalTrackerAdapter
from aios.common import context, sqlite_ro
from aios.console.sources import ReadOnlyTracker
from aios.gateway.store import ActionStore
from aios.tools import demo


def _remove(journal: Path) -> None:
    for _ in range(200):  # Windows refuses while SQLite has the file open for its check
        try:
            journal.unlink()
            return
        except PermissionError:
            time.sleep(0.01)


def test_a_read_outlives_the_rollback_of_another_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1. What a reader sees in that moment: a journal that looks like recovery work, and nobody who holds a lock."""
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    LocalTrackerAdapter().create("case", {"process_id": "o2c", "title": "a case", "facts": {}}, "a case")
    store = ActionStore()
    reads: dict[Path, Callable[[], Any]] = {
        db.database_path(): lambda: read_tools.get_customer("C-1001"),
        store.path: store.list_all,
        context.get_context().data_dir / DB_FILENAME: lambda: ReadOnlyTracker().search(type="case"),
    }
    for path, read in reads.items():
        expected = read()
        journal = path.with_name(path.name + "-journal")
        journal.write_bytes(b"\x01" * 1024)
        gone = threading.Timer(0.5, _remove, [journal])
        gone.start()
        assert read() == expected, path
        gone.join()
    assert "error" not in read_tools.get_customer("C-1001")

    started = time.monotonic()
    with closing(db.connect_readonly()) as connection, pytest.raises(sqlite3.OperationalError) as refused:
        connection.execute("DELETE FROM customers")
    assert refused.value.sqlite_errorcode == sqlite3.SQLITE_READONLY and time.monotonic() - started < 2

    monkeypatch.setattr(sqlite_ro, "RETRY_SECONDS", 0.2)
    journal = db.database_path().with_name(db.database_path().name + "-journal")
    journal.write_bytes(b"\x01" * 1024)  # it stays: the read ends with the error as it was
    answer = read_tools.get_customer("C-1001")
    assert answer["error"]["code"] == "ERP_UNAVAILABLE" and "readonly database" in answer["error"]["message"]
    context._reset_for_tests()
