"""XAIOS-101: case ids stay unique when an inquiry's event write failed after its evidence was written."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import customer_input as ci
from aios.common import context
from aios.evidence import chain
from aios.tools import demo

TENANT = "demo-tw-mfg"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path
    context._reset_for_tests()


def _inquiry(customer: str, transaction_id: str, source_type: str = "initial_inquiry") -> dict[str, Any]:
    return ci.record_customer_input(
        "inquiry",
        {"customer_id": customer, "text": f"quote for {customer}"},
        {"type": source_type, "entered_by": "Amy", "transaction_id": transaction_id},
    )


def test_orphan_chain_keeps_its_case_id_and_is_not_shared(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_insert_event = ci._insert_event

    def boom(con: Any, req: Any) -> None:
        raise RuntimeError("event transaction failed")

    monkeypatch.setattr(ci, "_insert_event", boom)
    with pytest.raises(RuntimeError):
        _inquiry("C-1001", "T-1")
    monkeypatch.setattr(ci, "_insert_event", real_insert_event)

    second = _inquiry("C-1002", "T-2")
    assert second["case_id"] == "CASE-0002"  # CASE-0001 is held by T-1's orphan chain
    first = _inquiry("C-1001", "T-1")  # resend completes on its own chain
    assert first["case_id"] == "CASE-0001"

    one = chain.read("CASE-0001", kinds=["external_input"])
    two = chain.read("CASE-0002", kinds=["external_input"])
    assert [r["data"]["transaction_id"] for r in one] == ["T-1"]
    assert [r["data"]["transaction_id"] for r in two] == ["T-2"]
    assert one[0]["data"]["fields"]["customer_id"] == "C-1001"
    assert two[0]["data"]["fields"]["customer_id"] == "C-1002"


def test_source_type_is_recorded_as_given(erp: Path) -> None:
    result = _inquiry("C-1001", "T-9", source_type="portal")
    record = chain.read(result["case_id"], kinds=["external_input"])[0]
    assert record["data"]["source_type"] == "portal"
