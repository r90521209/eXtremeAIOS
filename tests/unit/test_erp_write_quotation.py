"""XAIOS-51: create_quotation / cancel_quotation and write-failure injection."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.adapters.erp.mock import db, writes
from aios.common import context, ids
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT
LINES = [{"product_id": "P-CN-0401", "qty": 100, "unit_price": 12.0}, {"product_id": "P-SW-1201", "qty": 2.5}]
ORDER = {
    "case_id": "CASE-1",
    "customer_id": "C-1001",
    "lines": LINES,
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary repository root (tenant config copy) and data root, database loaded."""
    root = tmp_path / "repo"
    shutil.copytree(REPO / TENANT_DIR, root / TENANT_DIR)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield root
    context._reset_for_tests()


def _set_faults(root: Path, section: Any) -> None:
    adapter = root / TENANT_DIR / "adapters" / "erp.mock.yaml"
    config = yaml.safe_load(adapter.read_text(encoding="utf-8"))
    config["fault_injection"] = section
    adapter.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8", newline="")


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _rows(sql: str) -> list[tuple[Any, ...]]:
    with closing(db.connect_readonly()) as connection:
        return connection.execute(sql).fetchall()


def _execute(sql: str) -> None:
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute(sql)


def _count(table: str) -> int:
    return _rows(f"SELECT count(*) FROM {table}")[0][0]


def _issue(writer: writes.MockErpWriter, key: str = "k-1", **changes: Any) -> dict[str, Any]:
    return writer.create_quotation(key, **{**ORDER, **changes})


def test_create_writes_one_issued_quotation_and_the_idempotency_record(erp: Path):
    result = _issue(writes.MockErpWriter())

    quotation_id = result["document_id"]
    assert quotation_id.startswith("Q-")
    ids.ulid_timestamp_ms(quotation_id[2:])
    [row] = _rows("SELECT id, case_id, customer_id, lines, payment_terms, valid_until, status FROM quotations")
    assert row[:3] == (quotation_id, "CASE-1", "C-1001")
    assert json.loads(row[3]) == LINES
    assert row[4:] == ("eom30", "2026-12-31", "issued")
    assert result["changes"][0]["row"]["lines"] == LINES
    [(key, operation, record)] = _rows("SELECT key, operation, result FROM idempotency")
    assert (key, operation) == ("k-1", "create_quotation")
    assert json.loads(record)["result"] == result


def test_replay_returns_the_first_result_and_writes_nothing(erp: Path):
    first = _issue(writes.MockErpWriter())
    before = _dump()
    # A new writer object (as after a gateway restart), with the customer meanwhile blocked.
    assert _issue(writes.MockErpWriter()) == first
    assert _dump() == before
    assert (_count("quotations"), _count("idempotency")) == (1, 1)
    _execute("UPDATE customers SET status = 'blocked' WHERE id = 'C-1001'")
    assert _issue(writes.MockErpWriter()) == first


@pytest.mark.parametrize(
    "changes",
    [
        {"case_id": "CASE-2"},
        {"customer_id": "C-1002"},
        {"lines": [{"product_id": "P-CN-0401", "qty": 101}]},
        {"payment_terms": "net30"},
        {"valid_until": "2027-01-31"},
    ],
)
def test_same_key_with_another_request_is_refused(erp: Path, changes: dict[str, Any]):
    writer = writes.MockErpWriter()
    _issue(writer)
    before = _dump()
    with pytest.raises(writes.IdempotencyConflict):
        _issue(writer, **changes)
    assert _dump() == before


def test_same_key_with_another_operation_is_refused(erp: Path):
    writer = writes.MockErpWriter()
    quotation_id = _issue(writer)["document_id"]
    before = _dump()
    with pytest.raises(writes.IdempotencyConflict):
        writer.cancel_quotation("k-1", quotation_id=quotation_id)
    assert _dump() == before


def test_previews_leave_no_trace_and_match_the_real_write(erp: Path):
    writer = writes.MockErpWriter()
    before = _dump()
    preview = _issue(writer, preview=True)
    assert _dump() == before
    assert preview["document_id"] == "PREVIEW"

    real = _issue(writer)  # the preview did not consume the key
    assert _count("quotations") == 1
    assert json.loads(json.dumps(real).replace(real["document_id"], "PREVIEW")) == preview

    before = _dump()
    cancel_preview = writer.cancel_quotation("k-2", quotation_id=real["document_id"], preview=True)
    assert _dump() == before
    assert writer.cancel_quotation("k-2", quotation_id=real["document_id"]) == cancel_preview
    assert _rows("SELECT status FROM quotations") == [("cancelled",)]


def test_preview_computes_the_change_even_for_a_used_key(erp: Path):
    writer = writes.MockErpWriter()
    _issue(writer)
    before = _dump()
    assert _issue(writer, preview=True)["document_id"] == "PREVIEW"
    assert _issue(writer, preview=True, payment_terms="net30")["changes"][0]["row"]["payment_terms"] == "net30"
    assert _dump() == before


def _line(**changes: Any) -> dict[str, Any]:
    return {"lines": [{"product_id": "P-CN-0401", "qty": 1, **changes}]}


@pytest.mark.parametrize(
    ("changes", "check"),
    [
        ({"customer_id": "C-NONE"}, "reference"),
        ({"customer_id": "C-1003"}, "state"),  # prospect
        ({"lines": []}, "input"),
        ({"lines": None}, "input"),
        ({"lines": ["P-CN-0401"]}, "input"),
        (_line(qty=-1), "input"),
        (_line(qty=0), "input"),
        (_line(qty="5"), "input"),
        (_line(qty=True), "input"),
        (_line(qty=float("nan")), "input"),
        (_line(qty=float("inf")), "input"),
        (_line(product_id="P-NONE"), "reference"),
        (_line(product_id=None), "input"),
        ({"case_id": ""}, "input"),
        ({"payment_terms": None}, "input"),
        ({"valid_until": 20261231}, "input"),
    ],
)
@pytest.mark.parametrize("preview", [False, True])
def test_invalid_quotation_is_refused_and_nothing_remains(
    erp: Path, changes: dict[str, Any], check: str, preview: bool
):
    before = _dump()
    with pytest.raises(writes.IntegrityRejected) as caught:
        _issue(writes.MockErpWriter(), preview=preview, **changes)
    assert caught.value.check == check
    assert _dump() == before


def test_cancel_changes_only_the_status_and_replays(erp: Path):
    writer = writes.MockErpWriter()
    quotation_id = _issue(writer)["document_id"]
    [before] = _rows("SELECT id, case_id, customer_id, lines, payment_terms, valid_until FROM quotations")

    first = writer.cancel_quotation("k-2", quotation_id=quotation_id)

    assert first["document_id"] == quotation_id
    assert _rows("SELECT status FROM quotations") == [("cancelled",)]
    assert _rows("SELECT id, case_id, customer_id, lines, payment_terms, valid_until FROM quotations") == [before]
    snapshot = _dump()
    assert writer.cancel_quotation("k-2", quotation_id=quotation_id) == first
    assert _dump() == snapshot


def test_cancelling_a_cancelled_quotation_succeeds_without_a_change(erp: Path):
    writer = writes.MockErpWriter()
    quotation_id = _issue(writer)["document_id"]
    writer.cancel_quotation("k-2", quotation_id=quotation_id)
    quotations = _rows("SELECT * FROM quotations")

    again = writer.cancel_quotation("k-3", quotation_id=quotation_id)

    assert (again["document_id"], again["changes"]) == (quotation_id, [])
    assert _rows("SELECT * FROM quotations") == quotations
    assert _count("idempotency") == 3


@pytest.mark.parametrize("status", ["accepted", "rejected", None])
def test_only_an_issued_quotation_can_be_cancelled(erp: Path, status: str | None):
    writer = writes.MockErpWriter()
    quotation_id = _issue(writer)["document_id"]
    _execute(f"UPDATE quotations SET status = {'NULL' if status is None else repr(status)}")
    before = _dump()
    with pytest.raises(writes.IntegrityRejected) as caught:
        writer.cancel_quotation("k-2", quotation_id=quotation_id)
    assert caught.value.check == "state"
    assert _dump() == before


def test_cancelling_an_unknown_quotation_is_refused(erp: Path):
    before = _dump()
    with pytest.raises(writes.IntegrityRejected) as caught:
        writes.MockErpWriter().cancel_quotation("k-1", quotation_id="Q-NONE")
    assert caught.value.check == "reference"
    assert _dump() == before


@pytest.mark.parametrize("source", ["config", "argument"])
def test_injected_failures_hit_only_the_named_operation_and_then_recover(erp: Path, source: str):
    other = writes.MockErpWriter({})
    existing = _issue(other, "k-0")["document_id"]
    if source == "config":
        _set_faults(erp, {"write_failure_rate": 0.0, "operations": {"create_quotation": {"fail_times": 2}}})
        writer = writes.MockErpWriter()
    else:
        writer = writes.MockErpWriter({"create_quotation": 2})
    before = _dump()

    # Neither previews nor replays are writes: they do not use up the failures.
    _issue(writer, "k-1", preview=True)
    _issue(writer, "k-0")
    with pytest.raises(writes.InjectedFailure):
        _issue(writer, "k-1")
    assert _dump() == before
    writer.cancel_quotation("k-cancel", quotation_id=existing)
    before = _dump()
    with pytest.raises(writes.InjectedFailure):
        _issue(writer, "k-2")
    assert _dump() == before

    _issue(writer, "k-3")
    assert _count("quotations") == 2
    assert [r[0] for r in _rows("SELECT key FROM idempotency ORDER BY key")] == ["k-0", "k-3", "k-cancel"]


def test_shipped_config_and_a_missing_section_inject_nothing(erp: Path):
    for key in ("k-1", "k-2", "k-3"):
        _issue(writes.MockErpWriter(), key)
    _set_faults(erp, None)
    _issue(writes.MockErpWriter(), "k-4")
    assert _count("quotations") == 4


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ({"operations": {"create_quotatoin": {"fail_times": 1}}}, "fault_injection.operations.create_quotatoin"),
        ({"operations": {"create_quotation": {"fail_times": -1}}}, "create_quotation.fail_times"),
        ({"operations": {"create_quotation": {"fail_times": 1.5}}}, "create_quotation.fail_times"),
        ({"operations": {"create_quotation": {"fail_times": "2"}}}, "create_quotation.fail_times"),
        ({"operations": {"create_quotation": {"fail_times": True}}}, "create_quotation.fail_times"),
        ({"operations": {"create_quotation": {"fail_time": 1}}}, "fault_injection.operations.create_quotation"),
        ({"operations": {"create_quotation": 2}}, "fault_injection.operations.create_quotation"),
        ({"operations": None}, "fault_injection.operations"),
        ({"operation": {}}, "fault_injection.operation "),
        ({"write_failure_rate": 0.5}, "fault_injection.write_failure_rate"),
        ({"duplicate_event_rate": 0.5}, "fault_injection.duplicate_event_rate"),
        ({"delayed_response_ms": 10}, "fault_injection.delayed_response_ms"),
        (["create_quotation"], "fault_injection must be a mapping"),
    ],
)
def test_unusable_fault_config_is_refused_naming_the_field(erp: Path, section: Any, field: str):
    _set_faults(erp, section)
    with pytest.raises(writes.FaultConfigError) as caught:
        writes.MockErpWriter()
    assert field in str(caught.value)


@pytest.mark.parametrize("override", [{"nope": 1}, {"create_quotation": -1}])
def test_the_program_override_is_validated_the_same_way(erp: Path, override: dict[str, int]):
    with pytest.raises(writes.FaultConfigError):
        writes.MockErpWriter(override)
