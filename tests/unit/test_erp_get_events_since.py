"""XAIOS-86: get_events compares ``since`` as a time, not as text."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_tools
from aios.common import context
from aios.tools import demo

E0 = "2025-12-31T23:59:59.999999Z"
E1 = "2026-01-01T00:00:00.123456Z"
E2 = "2026-01-01T00:00:01.000000Z"
ZERO = "2026-01-01T00:00:00Z"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    with closing(db.connect_readwrite()) as con, con:
        con.execute("DELETE FROM events")
        con.executemany(
            "INSERT INTO events (type, case_id, content, occurred_at, processed) VALUES (?, ?, ?, ?, 0)",
            [("t.a", "CASE-1", "E0", E0), ("t.a", "CASE-1", "E1", E1), ("t.b", "CASE-2", "E2", E2)],
        )
    yield tmp_path
    context._reset_for_tests()


def _add(*rows: tuple[str, str, str, str]) -> None:
    """Rows are (type, occurred_at, content, unused)."""
    with closing(db.connect_readwrite()) as con, con:
        con.executemany(
            "INSERT INTO events (type, case_id, content, occurred_at, processed) VALUES (?, 'CASE-1', ?, ?, 0)",
            [(r[0], r[2], r[1]) for r in rows],
        )


def _seqs(result: dict[str, Any]) -> list[int]:
    assert set(result) == {"events"}, result
    return [e["seq"] for e in result["events"]]


def _ids() -> dict[str, int]:
    with closing(db.connect_readonly()) as con:
        return {r[0]: r[1] for r in con.execute("SELECT content, seq FROM events")}


def test_since_without_fraction_includes_events_in_that_second(erp):
    ids = _ids()
    assert _seqs(read_tools.get_events(since=ZERO)) == [ids["E1"], ids["E2"]]


def test_since_with_fraction_is_inclusive_exact_boundary(erp):
    ids = _ids()
    assert _seqs(read_tools.get_events(since="2026-01-01T00:00:00.123456Z")) == [ids["E1"], ids["E2"]]
    assert _seqs(read_tools.get_events(since="2026-01-01T00:00:00.123457Z")) == [ids["E2"]]


@pytest.mark.parametrize(
    "since",
    ["2026-01-01T00:00:00+00:00", "2026-01-01T08:00:00+08:00", "2026-01-01T00:00:00", "2026-01-01"],
)
def test_other_iso_forms_equal_z_form(erp, since):
    expected = read_tools.get_events(since=ZERO)
    assert len(expected["events"]) == 2
    assert read_tools.get_events(since=since) == expected


def test_old_naive_stored_value_still_matches(erp):
    _add(("t.old", "2026-12-01T00:00:00", "OLD", ""))
    ids = _ids()
    result = read_tools.get_events(since="2026-12-01T00:00:00")
    assert _seqs(result) == [ids["OLD"]]
    assert result["events"][0]["occurred_at"] == "2026-12-01T00:00:00"


@pytest.mark.parametrize("since", ["not-a-time", "", "   ", 5, ["x"]])
def test_invalid_since_is_schema_violation(erp, since):
    result = read_tools.get_events(since=since)
    assert set(result) == {"error"}
    assert result["error"]["code"] == "SCHEMA_VIOLATION"


def test_unparsable_since_message_names_iso_8601(erp):
    assert "ISO 8601" in read_tools.get_events(since="yesterday")["error"]["message"]


def test_null_or_unparsable_occurred_at_never_matches(erp):
    with closing(db.connect_readwrite()) as con, con:
        con.execute("INSERT INTO events (type, content, occurred_at, processed) VALUES ('t.n', 'NULL', NULL, 0)")
        con.execute("INSERT INTO events (type, content, occurred_at, processed) VALUES ('t.n', 'BAD', 'garbage', 0)")
    ids = _ids()
    with_since = _seqs(read_tools.get_events(since="2000-01-01T00:00:00Z"))
    assert ids["NULL"] not in with_since
    assert ids["BAD"] not in with_since
    without = _seqs(read_tools.get_events())
    assert ids["NULL"] in without
    assert ids["BAD"] in without


def test_order_by_seq_with_filters_and_shape(erp):
    # seq order differs from occurred_at order: the later seq has the earlier time.
    _add(("t.a", "2026-06-01T00:00:00.5Z", "LATE", ""), ("t.a", "2026-03-01T00:00:00Z", "EARLY", ""))
    ids = _ids()
    result = read_tools.get_events(case_id="CASE-1", since="2026-01-01T00:00:00Z", types=["t.a"])
    assert _seqs(result) == [ids["E1"], ids["LATE"], ids["EARLY"]]
    assert set(result["events"][0]) == {
        "seq", "type", "case_id", "related_document_id", "content", "occurred_at", "processed", "source",
    }
    assert result["events"][0]["occurred_at"] == E1
    assert isinstance(result["events"][0]["content"], dict)
    assert isinstance(result["events"][0]["source"], dict)
    assert read_tools.get_events(since=ZERO, types=[]) == {"events": []}


def test_database_bytes_unchanged_and_readonly_connection(erp, monkeypatch):
    path = db.database_path()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    used = []
    real = db.connect_readonly
    monkeypatch.setattr(db, "connect_readonly", lambda *a, **k: used.append(1) or real(*a, **k))
    for since in [ZERO, "2026-01-01", "bad", 5]:
        read_tools.get_events(since=since)
    assert used
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
