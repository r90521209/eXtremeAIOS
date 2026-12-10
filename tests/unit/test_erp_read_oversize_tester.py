"""XAIOS-85 independent tests: bounded input size and bounded echoes of the mock ERP read tools."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db, read_common, read_tools
from aios.common import context
from aios.tools import demo

LIMIT = 1000
Call = Callable[[str], dict[str, Any]]

# Every caller string of every read tool: name -> call taking the string under test.
STRING_INPUTS: dict[str, Call] = {
    "find_customers.query": lambda s: read_tools.find_customers(s),
    "find_products.query": lambda s: read_tools.find_products(s),
    "get_customer.customer_id": lambda s: read_tools.get_customer(s),
    "get_product.product_id": lambda s: read_tools.get_product(s),
    "get_price.product_id": lambda s: read_tools.get_price(s, 1),
    "get_price.customer_id": lambda s: read_tools.get_price("P-CN-0401", 1, s),
    "get_document.doc_id": lambda s: read_tools.get_document("quotation", s),
    "get_document.doc_type": lambda s: read_tools.get_document(s, "Q-1"),
    "search_documents.doc_type": lambda s: read_tools.search_documents(s),
    "search_documents.filter_value": lambda s: read_tools.search_documents(
        "quotation", {"status": s}
    ),
    "search_documents.filter_key": lambda s: read_tools.search_documents(
        "quotation", {s: "x"}
    ),
    "get_events.case_id": lambda s: read_tools.get_events(case_id=s),
    "get_events.since": lambda s: read_tools.get_events(since=s),
    "get_events.types_item": lambda s: read_tools.get_events(types=["ok", s]),
}


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path
    context._reset_for_tests()


def _db_bytes(root: Path) -> str:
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


def _too_long(result: dict[str, Any]) -> bool:
    return "error" in result and "too long" in result["error"]["message"]


def _no_run(message: str, char: str, n: int = 81) -> None:
    assert char * n not in message


# --- AC: oversize LIKE query / too many types ------------------------------------------------


@pytest.mark.parametrize("name", ["find_customers", "find_products"])
def test_ac_huge_like_query(erp, name):
    result = getattr(read_tools, name)("a" * 100000)
    _violation(result)
    assert "customers" not in result and "products" not in result


def test_ac_huge_types(erp):
    result = read_tools.get_events(types=["x"] * 300000)
    _violation(result)
    assert "events" not in result


# --- AC: every string input limited at 1000 --------------------------------------------------


@pytest.mark.parametrize("name", list(STRING_INPUTS))
def test_ac_string_1001_rejected(erp, name):
    message = _violation(STRING_INPUTS[name]("a" * (LIMIT + 1)))
    assert "too long" in message and "1000" in message


@pytest.mark.parametrize("name", list(STRING_INPUTS))
def test_ac_string_1000_not_rejected_for_length(erp, name):
    result = STRING_INPUTS[name]("a" * LIMIT)
    assert not _too_long(result), name
    if "error" in result:
        assert result["error"]["code"] in {"NOT_FOUND", "SCHEMA_VIOLATION"}


@pytest.mark.parametrize("name", list(STRING_INPUTS))
@pytest.mark.parametrize("text", ["語" * LIMIT, "😀" * LIMIT, "é" * LIMIT])
def test_multibyte_counts_characters_not_bytes(erp, name, text):
    assert not _too_long(STRING_INPUTS[name](text))
    assert _too_long(STRING_INPUTS[name](text + text[0]))


@pytest.mark.parametrize("name", list(STRING_INPUTS))
def test_whitespace_only_string_is_still_rejected_or_ok(erp, name):
    long_ws = STRING_INPUTS[name](" " * (LIMIT + 1))
    # Never an unavailable/internal error; either rejected (empty / too long) or a normal result.
    if "error" in long_ws:
        assert long_ws["error"]["code"] in {"SCHEMA_VIOLATION", "NOT_FOUND"}
        assert long_ws["error"]["retryable"] is False


def test_ac_boundary_like_chars_at_1000(erp):
    assert read_tools.find_customers("%_" * (LIMIT // 2)) == {"customers": []}
    assert read_tools.find_customers("%" * LIMIT) is not None
    assert "error" not in read_tools.find_customers("_" * LIMIT)
    assert read_tools.find_products("\\%" * (LIMIT // 2)) == {"products": []}
    assert _too_long(read_tools.find_customers("%" * (LIMIT + 1)))


def test_ac_types_100_vs_101(erp):
    assert "events" in read_tools.get_events(types=["t"] * 100)
    message = _violation(read_tools.get_events(types=["t"] * 101))
    assert "too many" in message and "100" in message
    assert read_tools.get_events(types=[]) == {"events": []}


def test_types_count_checked_before_item_types(erp):
    _violation(read_tools.get_events(types=[1] * 300000))


# --- AC: wrong types unchanged ---------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: read_tools.get_events(types="abc"),
        lambda: read_tools.get_events(types=["a", 1]),
        lambda: read_tools.get_events(types=("a",)),
        lambda: read_tools.get_events(types={"a": 1}),
        lambda: read_tools.find_customers(5),
        lambda: read_tools.find_customers(None),
        lambda: read_tools.find_products(1.5),
        lambda: read_tools.find_products(True),
        lambda: read_tools.get_customer(None),
        lambda: read_tools.get_customer(True),
        lambda: read_tools.get_customer(1.5),
        lambda: read_tools.get_customer(""),
        lambda: read_tools.get_customer("   "),
        lambda: read_tools.get_price("P-CN-0401", True),
        lambda: read_tools.get_price("P-CN-0401", float("nan")),
        lambda: read_tools.get_price("P-CN-0401", 10**400),
        lambda: read_tools.get_price("P-CN-0401", 1, 7),
        lambda: read_tools.get_events(case_id=3),
        lambda: read_tools.get_events(since=3),
        lambda: read_tools.search_documents("quotation", {"status": None}),
        lambda: read_tools.search_documents("quotation", {1: "x"}),
        lambda: read_tools.search_documents("quotation", {(1, 2): "x"}),
        lambda: read_tools.search_documents("quotation", {"status": {"a": [1]}}),
        lambda: read_tools.search_documents("quotation", ["status"]),
        lambda: read_tools.search_documents("quotation", None, 0),
        lambda: read_tools.search_documents("quotation", None, 101),
        lambda: read_tools.search_documents("quotation", None, True),
        lambda: read_tools.search_documents("quotation", None, 1.0),
        lambda: read_tools.find_customers("a", -1),
    ],
)
def test_ac_wrong_types_unchanged(erp, call):
    _violation(call())


def test_limit_edges_still_work(erp):
    assert "documents" in read_tools.search_documents("quotation", None, 1)
    assert "documents" in read_tools.search_documents("quotation", None, 100)
    assert "customers" in read_tools.find_customers("a", 100)


def test_doc_types_without_table(erp):
    contract = sorted(read_common.contract_doc_types() - set(read_common.DOC_TABLES))
    assert contract
    for doc_type in contract:
        assert read_tools.search_documents(doc_type) == {"documents": []}
        assert (
            read_tools.get_document(doc_type, "x" * LIMIT)["error"]["code"]
            == "NOT_FOUND"
        )
        _violation(read_tools.search_documents(doc_type, {"status": "x"}))
        assert _too_long(read_tools.get_document(doc_type, "x" * (LIMIT + 1)))


# --- AC: bounded echoes ----------------------------------------------------------------------


class _NastyRepr:
    def __repr__(self) -> str:
        return "N" * 10_000_000


class _RaisingRepr:
    def __repr__(self) -> str:
        raise RuntimeError("boom")


def _hostile_values() -> list[Any]:
    return [
        ["q" * 500] * 300000,
        {str(i): "q" * 500 for i in range(50000)},
        {1: {2: [3, {4: "q" * 500}]}},
        10**5000,
        -(10**5000),
        float("inf"),
        _NastyRepr(),
        _RaisingRepr(),
        b"q" * 1_000_000,
        {"q" * 500},
        (("q" * 500),) * 100000,
        "q" * 1_000_000,
    ]


@pytest.mark.parametrize("index", range(12))
def test_hostile_values_bounded_in_every_echo(erp, index):
    value = _hostile_values()[index]
    start = time.monotonic()
    calls = [
        lambda: read_tools.find_customers(value),
        lambda: read_tools.find_products(value),
        lambda: read_tools.get_customer(value),
        lambda: read_tools.get_product(value),
        lambda: read_tools.get_price(value, 1),
        lambda: read_tools.get_price("P-CN-0401", value),
        lambda: read_tools.get_price("P-CN-0401", 1, value),
        lambda: read_tools.get_document(value, "x"),
        lambda: read_tools.get_document("quotation", value),
        lambda: read_tools.search_documents(value),
        lambda: read_tools.search_documents("quotation", value),
        lambda: read_tools.search_documents("quotation", {"status": value}),
        lambda: (
            read_tools.search_documents("quotation", {value: "x"})
            if _hashable(value)
            else {"error": {}}
        ),
        lambda: read_tools.search_documents("quotation", None, value),
        lambda: read_tools.get_events(case_id=value),
        lambda: read_tools.get_events(since=value),
        lambda: read_tools.get_events(types=value),
        lambda: read_tools.get_events(types=["a", value]),
    ]
    for call in calls:
        result = call()
        if result == {"error": {}}:
            continue
        message = _violation(result)
        assert not re.search(r"[qN]{81}", message)
    assert time.monotonic() - start < 5


def _hashable(value: Any) -> bool:
    try:
        hash(value)
    except TypeError:
        return False
    return True


def test_shown_contract():
    assert read_common.shown("abc") == "'abc'"
    assert read_common.shown(5) == "5"
    assert read_common.shown(None) == "None"
    for value in [
        "z" * 79,
        "z" * 80,
        "z" * 81,
        "z" * 5000,
        "\n" * 100,
        "'" * 100,
        "語" * 100,
    ]:
        out = read_common.shown(value)
        assert len(out) <= read_common.MAX_ECHO_CHARS + 3
        if len(repr(value)) > 80:
            assert out.endswith("...")
        else:
            assert out == repr(value)
    for value in _hostile_values():
        assert len(read_common.shown(value)) <= 83


def test_shown_cost_does_not_scale_with_container():
    big = ["x"] * 3_000_000
    start = time.monotonic()
    for _ in range(100):
        read_common.shown(big)
    assert time.monotonic() - start < 1


def test_echoed_text_cut_at_80_plus_marker(erp):
    big = "z" * 1000
    messages = [
        _violation(read_tools.get_document(big[:LIMIT], "x")),  # unknown doc_type echo
        _violation(read_tools.get_events(since=big)),
        _violation(read_tools.search_documents("quotation", {big: "x"})),
        _violation(read_tools.search_documents("quotation", {"status": [big]})),
        _violation(read_tools.get_events(types=["ok", [big]])),
        _violation(read_tools.get_customer([big])),
    ]
    for message in messages:
        _no_run(message, "z")
    for message in messages[:3]:
        assert "..." in message


def test_filter_key_message_bounded_with_1000_char_key(erp):
    message = _violation(read_tools.search_documents("quotation", {"k" * LIMIT: "x"}))
    _no_run(message, "k")
    assert "customer_id" in message and "status" in message


def test_not_found_messages_bounded(erp):
    big = "n" * LIMIT
    for result in (
        read_tools.get_customer(big),
        read_tools.get_product(big),
        read_tools.get_price(big, 1),
        read_tools.get_document("quotation", big),
        read_tools.get_document("invoice", big),
    ):
        assert result["error"]["code"] == "NOT_FOUND"
        assert result["error"]["retryable"] is False
        _no_run(result["error"]["message"], "n")
        assert len(result["error"]["message"]) <= 500


def test_not_found_short_value_fully_echoed(erp):
    assert "'nope'" in read_tools.get_customer("nope")["error"]["message"]
    assert "'nope'" in read_tools.get_product("nope")["error"]["message"]


# --- AC: keywords preserved ------------------------------------------------------------------


def test_keywords_preserved(erp):
    message = _violation(read_tools.search_documents("quotation", {"bogus": "x"}))
    assert "customer_id" in message and "status" in message and "'bogus'" in message
    message = _violation(read_tools.get_events(since="yesterday"))
    assert "ISO 8601" in message and "'yesterday'" in message
    assert "'weird'" in _violation(read_tools.get_document("weird", "x"))
    assert len(_violation(read_tools.get_customer(5)).split()) >= 3


# --- AC: no caller text in non-data fields ---------------------------------------------------


def test_marker_not_in_stderr_or_error_keys(erp, capsys):
    marker = "UNIQ-MARK-" + "m" * 2000
    results = [
        read_tools.find_customers(marker),
        read_tools.get_events(types=[marker]),
        read_tools.get_events(types=[marker] * 300),
        read_tools.search_documents("quotation", {marker: "x"}),
        read_tools.search_documents("quotation", {"status": marker}),
        read_tools.get_document(marker, "x"),
        read_tools.get_events(since=marker[:LIMIT]),
    ]
    for result in results:
        error = result["error"]
        assert set(error) == {"code", "message", "retryable"}
        assert error["code"] == "SCHEMA_VIOLATION" and error["retryable"] is False
        assert "UNIQ-MARK" not in error["code"]
    captured = capsys.readouterr()
    assert "UNIQ-MARK" not in captured.err and "INTERNAL_ERROR" not in captured.err


# --- AC: read-only, DB not opened ------------------------------------------------------------


def test_rejected_calls_do_not_open_db_and_db_unchanged(erp, monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("database must not be opened")

    before = _db_bytes(erp)
    monkeypatch.setattr(db, "connect_readonly", boom)
    for call in STRING_INPUTS.values():
        _violation(call("a" * (LIMIT + 1)))
    _violation(read_tools.find_customers("a" * 100000))
    _violation(read_tools.find_products("a" * 100000))
    _violation(read_tools.get_events(types=["x"] * 300000))
    _violation(read_tools.get_events(types=["x"] * 101))
    _violation(read_tools.find_customers(["a"] * 300000))
    _violation(read_tools.get_events(types=["x", ["y"] * 300000]))
    assert _db_bytes(erp) == before


# --- AC: real DB failure stays retryable -----------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: read_tools.find_customers("a"),
        lambda: read_tools.find_products("a"),
        lambda: read_tools.get_customer("C-1"),
        lambda: read_tools.get_product("P-1"),
        lambda: read_tools.get_price("P-1", 1),
        lambda: read_tools.get_document("quotation", "Q-1"),
        lambda: read_tools.search_documents("quotation"),
        lambda: read_tools.get_events(),
        lambda: read_tools.get_events(types=["t"] * 100),
        lambda: read_tools.find_customers("a" * LIMIT),
    ],
)
def test_ac_missing_database_is_retryable(tmp_path, monkeypatch, call):
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "missing"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    try:
        error = call()["error"]
    finally:
        context._reset_for_tests()
    assert error["code"] == "ERP_UNAVAILABLE" and error["retryable"] is True


# --- AC: pinned constants and no raw caller echo left ----------------------------------------


def test_limits_pinned():
    assert (
        read_common.MAX_TEXT_CHARS,
        read_common.MAX_LIST_ITEMS,
        read_common.MAX_ECHO_CHARS,
    ) == (1000, 100, 80)


def test_no_unbounded_repr_echo_in_read_modules():
    root = Path(read_common.__file__).parent
    for name in ("read_common.py", "read_tools.py"):
        text = (root / name).read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            if "!r}" in line or re.search(r"\{repr\(", line):
                pytest.fail(
                    f"{name}:{number} echoes a value with repr outside shown(): {line.strip()}"
                )
