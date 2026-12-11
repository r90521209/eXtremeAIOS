"""XAIOS-101: initial inquiry input (record_customer_input type inquiry) and clock_start of ``demo reset``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import customer_input as ci
from aios.adapters.erp.mock import db
from aios.common import context
from aios.evidence import chain
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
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


def _source(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"type": "initial_inquiry", "entered_by": "Amy", "transaction_id": "T-1"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"customer_id": "C-1001", "text": "Please quote 100 pcs"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _inquiry(fields: dict[str, Any] | None = None, source: dict[str, Any] | None = None) -> dict[str, Any]:
    return ci.record_customer_input("inquiry", _fields() if fields is None else fields, _source() if source is None else source)


def _count(table: str) -> int:
    with closing(db.connect_readonly()) as con:
        return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_inquiry_creates_case_event_and_evidence(erp: Path) -> None:
    result = _inquiry()
    assert result["case_id"] == "CASE-0001"
    assert result["event_type"] == "customer.inquiry_received"
    with closing(db.connect_readonly()) as con:
        rows = con.execute("SELECT type, case_id, source FROM events").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("customer.inquiry_received", "CASE-0001")]
    assert json.loads(rows[0][2])["type"] == "initial_inquiry"
    assert len(chain.read("CASE-0001", kinds=["external_input"])) == 1
    assert chain.verify("CASE-0001").ok
