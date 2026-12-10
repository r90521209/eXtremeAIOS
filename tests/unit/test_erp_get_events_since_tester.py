"""XAIOS-86 (tester): get_events compares ``since`` as a time, not as text."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_tools
from aios.common import context
from aios.tools import demo

TENANT = "demo-tw-mfg"
E0 = "2025-12-31T23:59:59.999999Z"
E1 = "2026-01-01T00:00:00.123456Z"
E2 = "2026-01-01T00:00:01.000000Z"
KEYS = {
    "seq",
    "type",
    "case_id",
    "related_document_id",
    "content",
    "occurred_at",
    "processed",
    "source",
}


def _insert(rows: list[tuple[Any, ...]]) -> None:
    """rows: (type, case_id, occurred_at, content)"""
    with closing(db.connect_readwrite()) as con, con:
        con.executemany(
            "INSERT INTO events (type, case_id, related_document_id, content, occurred_at, processed, source) "
            'VALUES (?, ?, NULL, ?, ?, 0, \'{"origin": "x"}\')',
            [(t, c, body, at) for t, c, at, body in rows],
        )


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    with closing(db.connect_readwrite()) as con, con:
        con.execute("DELETE FROM events")
    yield tmp_path
    context._reset_for_tests()


@pytest.fixture
def three(erp):
    _insert([("t", "C", E0, "e0"), ("t", "C", E1, "e1"), ("t", "C", E2, "e2")])


def _bodies(since: Any, **kw: Any) -> list[str]:
    result = read_tools.get_events(since=since, **kw)
    assert set(result) == {"events"}, result
    return [e["content"]["untrusted"] for e in result["events"]]


def _hash() -> str:
    return hashlib.sha256(db.database_path().read_bytes()).hexdigest()


def test_no_fraction_since_includes_same_second(three):
    assert _bodies("2026-01-01T00:00:00Z") == ["e1", "e2"]


def test_fraction_since_is_inclusive_exact_boundary(three):
    assert _bodies("2026-01-01T00:00:00.123456Z") == ["e1", "e2"]
    assert _bodies("2026-01-01T00:00:00.123457Z") == ["e2"]
    assert _bodies("2026-01-01T00:00:01Z") == ["e2"]
    assert _bodies("2026-01-01T00:00:01.000001Z") == []


@pytest.mark.parametrize(
    "since",
    [
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T08:00:00+08:00",
        "2026-01-01T00:00:00",
        "2026-01-01",
        "2026-01-01T00:00:00.000000Z",
        "2025-12-31T16:00:00-08:00",
    ],
)
def test_equivalent_forms_equal_z_form(three, since):
    assert _bodies(since) == _bodies("2026-01-01T00:00:00Z") == ["e1", "e2"]


def test_old_naive_stored_value_matches(erp):
    _insert([("t", "C", "2026-12-01T00:00:00", "old")])
    assert _bodies("2026-12-01T00:00:00") == ["old"]
    assert _bodies("2026-12-01T00:00:00Z") == ["old"]
    assert _bodies("2026-12-01T00:00:00.5Z") == []


@pytest.mark.parametrize(
    "bad", ["not-a-time", "", "   ", 5, ["x"], "2026-13-45", "yesterday"]
)
def test_invalid_since_schema_violation(three, bad):
    result = read_tools.get_events(since=bad)
    assert set(result) == {"error"}
    assert result["error"]["code"] == "SCHEMA_VIOLATION"


def test_null_occurred_at(erp):
    _insert([("t", "C", None, "null"), ("t", "C", E1, "e1")])
    assert _bodies("2000-01-01T00:00:00Z") == ["e1"]
    assert _bodies(None) == ["null", "e1"]


def test_unparsable_stored_value_not_matched(erp):
    _insert([("t", "C", "garbage", "bad"), ("t", "C", E1, "e1")])
    assert _bodies("2000-01-01") == ["e1"]


def test_combined_filters_ordered_by_seq(erp):
    _insert(
        [
            ("a", "C1", "2026-03-01T00:00:00Z", "late-first"),  # seq 1, newest time
            ("a", "C1", "2026-02-01T00:00:00Z", "early-second"),  # seq 2
            ("b", "C1", "2026-03-01T00:00:00Z", "wrong-type"),
            ("a", "C2", "2026-03-01T00:00:00Z", "wrong-case"),
            ("a", "C1", "2025-01-01T00:00:00Z", "too-old"),
        ]
    )
    result = read_tools.get_events(case_id="C1", since="2026-01-01", types=["a"])
    assert [e["content"]["untrusted"] for e in result["events"]] == [
        "late-first",
        "early-second",
    ]
    seqs = [e["seq"] for e in result["events"]]
    assert seqs == sorted(seqs)


def test_shape_verbatim_and_wrapping(three):
    events = read_tools.get_events(since="2026-01-01T00:00:00Z")["events"]
    for event in events:
        assert set(event) == KEYS
        assert set(event["content"]) == {"untrusted"}
        assert set(event["source"]) == {"untrusted"}
    assert [e["occurred_at"] for e in events] == [E1, E2]


def test_types_empty(three):
    assert read_tools.get_events(types=[]) == {"events": []}
    assert read_tools.get_events(since="2026-01-01", types=[]) == {"events": []}


def test_read_only_bytes_unchanged(three):
    before = _hash()
    for since in ["2026-01-01T00:00:00Z", "x", 5, None, "2026-01-01+08:00"]:
        read_tools.get_events(since=since)
        read_tools.get_events(case_id="C", since=since, types=["t"])
    assert _hash() == before


# --- extra probes ---
@pytest.mark.parametrize(
    "since",
    [
        " 2026-01-01T00:00:00Z ",
        "2026-01-01t00:00:00z",
        "2026-01-01T00:00:00.123456789Z",
    ],
)
def test_probe_lenient_forms(three, since):
    # Whitespace, lowercase and 9-digit fractions parse on 3.11+ or are rejected cleanly; never silent wrong.
    result = read_tools.get_events(since=since)
    if "error" in result:
        assert result["error"]["code"] == "SCHEMA_VIOLATION"
    else:
        assert [e["content"]["untrusted"] for e in result["events"]] == ["e1", "e2"]


def test_probe_half_second_and_far_range(three):
    assert _bodies("2026-01-01T00:00:00.5Z") == ["e2"]
    assert _bodies("2999-01-01") == []
    assert _bodies("0001-01-01") == ["e0", "e1", "e2"]


def test_probe_stored_value_with_offset(erp):
    _insert([("t", "C", "2026-01-01T08:00:00+08:00", "off")])
    assert _bodies("2026-01-01T00:00:00Z") == ["off"]
    assert _bodies("2026-01-01T00:00:00.000001Z") == []


def test_probe_many_events_fast(erp):
    _insert(
        [
            ("t", "C", f"2026-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}.000000Z", str(i))
            for i in range(5000)
        ]
    )
    start = time.monotonic()
    result = read_tools.get_events(since="2026-01-01T00:30:00Z")
    assert time.monotonic() - start < 3
    assert len(result["events"]) > 0
