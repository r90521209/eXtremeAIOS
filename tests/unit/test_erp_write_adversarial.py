"""XAIOS-51 tester: concurrency, crashes, key reuse, edge values and A12 sabotage checks."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, writes
from aios.adapters.erp.mock import write_framework as framework
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
ORDER = {
    "case_id": "CASE-1",
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 1}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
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


def _issue(key: str = "k-1", writer: writes.MockErpWriter | None = None, **changes: Any) -> dict[str, Any]:
    return (writer or writes.MockErpWriter({})).create_quotation(key, **{**ORDER, **changes})


# --- two processes, one key ------------------------------------------------------------------

CHILD = """
import json, sys
from pathlib import Path
from aios.adapters.erp.mock import writes
order = json.loads(sys.argv[1])
writer = writes.MockErpWriter({})
Path(sys.argv[2]).touch()
try:
    print(json.dumps({"ok": writer.create_quotation("k-race", **order)["document_id"]}))
except writes.IdempotencyConflict:
    print(json.dumps({"conflict": True}))
"""


def _race(tmp_path: Path, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Start one process per order while the write lock is held, then let them all go."""
    ready = [tmp_path / f"ready-{index}" for index in range(len(orders))]
    environment = {**os.environ, "PYTHONPATH": str(REPO / "services")}
    with closing(sqlite3.connect(db.database_path(), isolation_level=None)) as gate:
        gate.execute("BEGIN IMMEDIATE")
        children = [
            subprocess.Popen(
                [sys.executable, "-c", CHILD, json.dumps(order), str(flag)],
                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for order, flag in zip(orders, ready, strict=True)
        ]
        deadline = time.monotonic() + 60
        while not all(flag.exists() for flag in ready):
            assert time.monotonic() < deadline, "children did not start"
            time.sleep(0.02)
        time.sleep(0.2)
        gate.execute("ROLLBACK")
    results = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err
        results.append(json.loads(out))
    return results


def test_concurrent_processes_with_the_same_key_write_once(erp: Path):
    results = _race(erp, [ORDER] * 3)
    assert len({result["ok"] for result in results}) == 1
    assert (_count("quotations"), _count("idempotency")) == (1, 1)


def test_concurrent_processes_with_the_same_key_and_other_content_conflict(erp: Path):
    results = _race(erp, [ORDER, {**ORDER, "case_id": "CASE-2"}])
    assert sorted(next(iter(result)) for result in results) == ["conflict", "ok"]
    assert (_count("quotations"), _count("idempotency")) == (1, 1)


# --- partial writes --------------------------------------------------------------------------

KILLED = """
import os
from aios.adapters.erp.mock import write_framework as framework
def apply(connection):
    connection.execute("INSERT INTO quotations (id, customer_id) VALUES ('Q-DEAD', 'C-1001')")
    os._exit(7)
framework.execute("stand_in", "k-dead", {}, apply)
"""


def test_a_process_killed_inside_the_transaction_leaves_nothing(erp: Path):
    before = _dump()
    child = subprocess.run(
        [sys.executable, "-c", KILLED],
        env={**os.environ, "PYTHONPATH": str(REPO / "services")},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert child.returncode == 7, child.stderr
    with closing(db.connect_readwrite()) as connection:  # recovers a left-over journal
        assert list(connection.iterdump()) == before


def test_a_commit_that_fails_leaves_nothing_and_the_key_stays_usable(
    erp: Path, monkeypatch: pytest.MonkeyPatch
):
    connect = db.connect_readwrite

    def impatient() -> sqlite3.Connection:
        connection = connect()
        connection.execute("PRAGMA busy_timeout = 0")
        return connection

    monkeypatch.setattr(db, "connect_readwrite", impatient)
    before = _dump()
    with closing(sqlite3.connect(db.database_path(), isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM quotations").fetchone()  # SHARED lock blocks COMMIT
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            _issue()
    assert _dump() == before
    _issue()
    assert (_count("quotations"), _count("idempotency")) == (1, 1)


def test_the_same_key_can_be_retried_after_an_injected_failure(erp: Path):
    writer = writes.MockErpWriter({"create_quotation": 1})
    with pytest.raises(writes.InjectedFailure):
        _issue(writer=writer)
    first = _issue(writer=writer)
    assert _issue(writer=writer) == first
    assert _count("quotations") == 1


# --- key reuse and preview -------------------------------------------------------------------


def test_a_cancel_key_cannot_be_reused_for_another_quotation_or_a_create(erp: Path):
    writer = writes.MockErpWriter({})
    first = _issue("k-1", writer)["document_id"]
    second = _issue("k-2", writer)["document_id"]
    writer.cancel_quotation("k-cancel", quotation_id=first)
    before = _dump()
    with pytest.raises(writes.IdempotencyConflict):
        writer.cancel_quotation("k-cancel", quotation_id=second)
    with pytest.raises(writes.IdempotencyConflict):
        _issue("k-cancel", writer)
    assert _dump() == before


def test_previews_do_not_touch_the_database_files(erp: Path):
    quotation_id = _issue()["document_id"]
    path = db.database_path()

    def snapshot() -> tuple[bytes, list[str]]:
        return path.read_bytes(), sorted(entry.name for entry in path.parent.iterdir())

    before = snapshot()
    writer = writes.MockErpWriter({})
    _issue("k-preview", writer, preview=True)
    writer.cancel_quotation("k-preview", quotation_id=quotation_id, preview=True)
    assert snapshot() == before


# --- edge values -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        {"qty": -0.0},
        {"qty": -5e-324},
        {"qty": float("-inf")},
        {"qty": 10**5000},
        {"qty": 1, "unit_price": float("nan")},
        {"qty": 1, "unit_price": float("inf")},
    ],
    ids=["negative_zero", "tiny_negative", "negative_inf", "unprintable_int", "price_nan", "price_inf"],
)
def test_unusable_numbers_are_refused_and_nothing_remains(erp: Path, line: dict[str, Any]):
    before = _dump()
    with pytest.raises(writes.IntegrityRejected) as caught:
        _issue(lines=[{"product_id": "P-CN-0401", **line}])
    assert caught.value.check == "input"
    assert _dump() == before


# --- A12: remove each protection and observe that what it protects breaks ---------------------


class _CommitsInsteadOfRollingBack(db.GuardedConnection):
    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        return super().execute("COMMIT" if sql == "ROLLBACK" else sql, *args)


def _remove_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    def connect() -> sqlite3.Connection:
        return sqlite3.connect(db.database_path(), factory=_CommitsInsteadOfRollingBack)

    monkeypatch.setattr(db, "connect_readwrite", connect)


def test_without_the_idempotency_lookup_a_replay_no_longer_returns_the_result(
    erp: Path, monkeypatch: pytest.MonkeyPatch
):
    _issue()
    monkeypatch.setattr(framework, "_replay", lambda *_: None)
    with pytest.raises(writes.IntegrityRejected):
        _issue()


def test_without_rollback_a_failed_operation_leaves_rows(erp: Path, monkeypatch: pytest.MonkeyPatch):
    def apply(connection: sqlite3.Connection) -> dict[str, Any]:
        connection.execute("INSERT INTO quotations (id, customer_id) VALUES ('Q-1', 'C-1001')")
        raise RuntimeError("boom")

    _remove_rollback(monkeypatch)
    with pytest.raises(RuntimeError):
        framework.execute("stand_in", "k-1", {}, apply)
    assert _count("quotations") == 1


def test_without_rollback_a_preview_leaves_a_trace(erp: Path, monkeypatch: pytest.MonkeyPatch):
    _remove_rollback(monkeypatch)
    _issue(preview=True)
    assert _count("quotations") == 1


def test_without_the_self_check_negative_stock_and_unbalanced_journals_are_committed(
    erp: Path, monkeypatch: pytest.MonkeyPatch
):
    def apply(connection: sqlite3.Connection) -> dict[str, Any]:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute("UPDATE inventory SET on_hand = -1")
        connection.execute(
            "INSERT INTO gl_entries (entry_no, period, account_id, debit, credit) VALUES ('J', 'p', 'a', 1, 0)"
        )
        return {}

    monkeypatch.setattr(framework, "_self_check", lambda _: None)
    framework.execute("stand_in", "k-1", {}, apply)
    assert _count("gl_entries") == 1


def test_without_the_operation_filter_other_operations_fail_too(erp: Path, monkeypatch: pytest.MonkeyPatch):
    quotation_id = _issue()["document_id"]

    def unfiltered(self: framework.FaultInjector, operation: str) -> None:
        if any(self._remaining.values()):
            raise framework.InjectedFailure(operation)

    monkeypatch.setattr(framework.FaultInjector, "check", unfiltered)
    with pytest.raises(writes.InjectedFailure):
        writes.MockErpWriter({"create_quotation": 2}).cancel_quotation("k-2", quotation_id=quotation_id)


# --- A11: the scanned directory is where the MCP servers are ----------------------------------


def test_every_configured_mcp_server_is_inside_the_scanned_package():
    servers = json.loads((REPO / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers
    for name, server in servers.items():
        assert server["args"][:1] == ["-m"] and server["args"][1].startswith("aios.servers."), name
