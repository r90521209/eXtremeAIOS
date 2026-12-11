"""XAIOS-85: oversize caller input is a non-retryable SCHEMA_VIOLATION and echoes are bounded."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_common, read_tools
from aios.common import context
from aios.tools import demo

T = 1000
LONG = "a" * (T + 1)
EXACT = "a" * T


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path
    context._reset_for_tests()


def _db_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.db")):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _violation(result: dict[str, Any]) -> str:
    assert set(result) == {"error"}, str(result)[:300]
    error = result["error"]
    assert set(error) == {"code", "message", "retryable"}
    assert error["code"] == "SCHEMA_VIOLATION", error["message"][:300]
    assert error["retryable"] is False
    assert len(error["message"]) <= 500
    return error["message"]


def _oversize_calls(size: str) -> list[tuple[str, Callable[[], dict[str, Any]]]]:
    return [
        ("get_customer.customer_id", lambda: read_tools.get_customer(size)),
        ("get_product.product_id", lambda: read_tools.get_product(size)),
        ("get_price.product_id", lambda: read_tools.get_price(size, 1)),
        ("get_price.customer_id", lambda: read_tools.get_price("P-CN-0401", 1, size)),
        ("get_document.doc_id", lambda: read_tools.get_document("quotation", size)),
        ("get_document.doc_type", lambda: read_tools.get_document(size, "Q-1")),
        ("search_documents.doc_type", lambda: read_tools.search_documents(size)),
        ("search_documents.filter", lambda: read_tools.search_documents("quotation", {"status": size})),
        ("get_events.case_id", lambda: read_tools.get_events(case_id=size)),
        ("get_events.since", lambda: read_tools.get_events(since=size)),
        ("get_events.types", lambda: read_tools.get_events(types=["ok", size])),
        ("find_customers.query", lambda: read_tools.find_customers(size)),
        ("find_products.query", lambda: read_tools.find_products(size)),
    ]


def test_limits_are_pinned():
    assert read_common.MAX_TEXT_CHARS == 1000
    assert read_common.MAX_LIST_ITEMS == 100
    assert read_common.MAX_ECHO_CHARS == 80


def test_huge_like_query_is_schema_violation(erp):
    for call in (read_tools.find_customers, read_tools.find_products):
        result = call("a" * 100000)
        _violation(result)
        assert "customers" not in result and "products" not in result


def test_too_many_types_is_schema_violation(erp):
    result = read_tools.get_events(types=["x"] * 300000)
    _violation(result)
    assert "events" not in result


@pytest.mark.parametrize("index", range(13))
def test_every_string_input_is_limited(erp, index):
    name, call = _oversize_calls(LONG)[index]
    message = _violation(call())
    assert "1000" in message, name


@pytest.mark.parametrize("index", range(13))
def test_exactly_max_length_is_not_rejected_for_length(erp, index):
    name, call = _oversize_calls(EXACT)[index]
    result = call()
    if "error" in result:
        assert "too long" not in result["error"]["message"], name
        assert result["error"]["code"] in {"NOT_FOUND", "SCHEMA_VIOLATION"}, name


def test_boundary_valid_inputs(erp):
    assert read_tools.find_customers("%_" * (T // 2)) == {"customers": []}
    assert "events" in read_tools.get_events(types=["t"] * 100)
    assert "too many items" in _violation(read_tools.get_events(types=["t"] * 101))
    assert "events" in read_tools.get_events(since="x" * T) or "ISO 8601" in _violation(
        read_tools.get_events(since="x" * T)
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda: read_tools.get_events(types="abc"),
        lambda: read_tools.get_events(types=["a", 1]),
        lambda: read_tools.find_customers(5),
        lambda: read_tools.find_products(None),
    ],
)
def test_wrong_types_still_schema_violation(erp, call):
    _violation(call())


def test_echoed_values_are_bounded(erp):
    big = "z" * T
    calls = [
        lambda: read_tools.get_customer(5),
        lambda: read_tools.get_document(big, "x"),
        lambda: read_tools.get_events(since=big),
        lambda: read_tools.search_documents("quotation", {big: "x"}),
        lambda: read_tools.search_documents("quotation", {"status": 5}),
        lambda: read_tools.search_documents("quotation", {"status": ["q" * T]}),
        lambda: read_tools.get_events(types=["ok", [big] * 50]),
        lambda: read_tools.find_customers([big] * 300000),
        lambda: read_tools.get_price("p", big),
        lambda: read_tools.find_customers("a", big),
        lambda: read_tools.get_customer(["q" * T] * 10),
    ]
    start = time.monotonic()
    for call in calls:
        message = _violation(call())
        for run in ("z" * 81, "q" * 81):
            assert run not in message
    assert time.monotonic() - start < 5


def test_shown_is_bounded_and_keeps_short_values():
    assert read_common.shown("abc") == "'abc'"
    assert read_common.shown(5) == "5"
    out = read_common.shown("z" * 5000)
    assert out.endswith("...") and len(out) <= 83
    assert len(read_common.shown(["x" * 100] * 300000)) <= 83
    assert len(read_common.shown(10**5000)) <= 83


def test_message_keywords_preserved(erp):
    message = _violation(read_tools.search_documents("quotation", {"bogus": "x"}))
    assert "customer_id" in message and "status" in message and "'bogus'" in message
    assert "ISO 8601" in _violation(read_tools.get_events(since="yesterday"))
    assert "'yesterday'" in _violation(read_tools.get_events(since="yesterday"))
    assert "'weird'" in _violation(read_tools.get_document("weird", "x"))


def test_not_found_echo_is_bounded(erp):
    for result in (
        read_tools.get_customer("n" * T),
        read_tools.get_product("n" * T),
        read_tools.get_price("n" * T, 1),
        read_tools.get_document("quotation", "n" * T),
        read_tools.get_document("invoice", "n" * T),
    ):
        error = result["error"]
        assert error["code"] == "NOT_FOUND"
        assert "n" * 81 not in error["message"] and len(error["message"]) <= 500


def test_marker_stays_out_of_non_data_fields_and_stderr(erp, capsys):
    marker = "UNIQUE-MARKER-" + "m" * T
    for result in (read_tools.find_customers(marker), read_tools.get_events(types=[marker])):
        error = result["error"]
        assert set(error) == {"code", "message", "retryable"}
        assert error["code"] == "SCHEMA_VIOLATION" and error["retryable"] is False
        assert "UNIQUE-MARKER" not in error["message"]
    assert "UNIQUE-MARKER" not in capsys.readouterr().err
    long_key = read_tools.search_documents("quotation", {marker: "x"})["error"]
    assert long_key["code"] == "SCHEMA_VIOLATION" and "UNIQUE-MARKER" not in long_key["message"]
    assert "UNIQUE-MARKER" not in capsys.readouterr().err


def test_rejected_calls_do_not_connect_and_do_not_write(erp, monkeypatch):
    def boom() -> None:
        raise AssertionError("database must not be opened")

    before = _db_hash(erp)
    monkeypatch.setattr(db, "connect_readonly", boom)
    for _, call in _oversize_calls(LONG):
        _violation(call())
    _violation(read_tools.find_customers("a" * 100000))
    _violation(read_tools.get_events(types=["x"] * 300000))
    _violation(read_tools.find_customers(["a"] * 300000))
    assert _db_hash(erp) == before


def test_real_database_failure_is_still_retryable(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "missing"))
    context._reset_for_tests()
    error = read_tools.find_customers("a")["error"]
    assert error["code"] == "ERP_UNAVAILABLE" and error["retryable"] is True
    context._reset_for_tests()
