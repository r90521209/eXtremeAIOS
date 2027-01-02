"""XAIOS-368: the console waits for a busy database, and its window says which source it could not read and why."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import DB_FILENAME, LocalTrackerAdapter
from aios.common import context
from aios.console import ConsoleService, sources

LOCKED_SECONDS = 6.0  # longer than the 5 seconds the console waited before
PAGE_GIVES_UP_SECONDS = 20  # portal/bind.js: after that the page no longer learns which source it was


def _get(service: ConsoleService, path: str) -> tuple[int, Any]:
    with closing(http.client.HTTPConnection("127.0.0.1", service.port, timeout=60)) as connection:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def test_a_read_waits_for_a_busy_tracker_and_a_failed_one_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """AC1."""
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    case_id = LocalTrackerAdapter().create("case", {"process_id": "o2c", "title": "a case", "facts": {}}, "a case").item["id"]
    database = context.get_context().data_dir / DB_FILENAME
    with (
        ConsoleService("demo", port=0).start() as service,
        closing(sqlite3.connect(database, isolation_level=None, check_same_thread=False)) as writer,
    ):
        status, expected = _get(service, "/api/overview")
        assert status == 200 and "tracker" not in expected["unavailable"] and case_id in json.dumps(expected["processes"])

        writer.execute("BEGIN EXCLUSIVE")
        release = threading.Timer(LOCKED_SECONDS, writer.execute, ["ROLLBACK"])
        release.start()
        started = time.monotonic()
        status, answer = _get(service, "/api/overview")
        assert status == 200 and time.monotonic() - started > LOCKED_SECONDS / 2
        release.join()
        assert "tracker" not in answer["unavailable"] and answer["processes"] == expected["processes"]
        assert _get(service, "/api/outbox")[1]["unavailable"] == ["erp"]  # no ERP database yet: nothing to report
        assert "could not be read" not in capfd.readouterr().err

        assert sources._BUSY_SECONDS < PAGE_GIVES_UP_SECONDS
        monkeypatch.setattr(sources, "_BUSY_SECONDS", 0.2)
        writer.execute("BEGIN EXCLUSIVE")  # it stays
        started = time.monotonic()
        status, answer = _get(service, f"/api/cases/{case_id}")
        assert (status, answer) == (503, {"error": "source_unavailable", "source": "tracker"})
        assert time.monotonic() - started < LOCKED_SECONDS  # the limit ended the wait, not SQLite's default
        status, answer = _get(service, "/api/overview")  # the page with every source still answers and names this one
        assert status == 200 and "tracker" in answer["unavailable"]
        written = capfd.readouterr().err
        # Only the source and the kind of error: no message text, no path.
        assert written.splitlines().count("console: tracker could not be read (SQLITE_BUSY)") >= 2
        assert str(tmp_path) not in written + json.dumps(answer) and DB_FILENAME not in written
        writer.execute("ROLLBACK")
    context._reset_for_tests()
