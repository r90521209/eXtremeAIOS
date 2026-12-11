"""XAIOS-53: record_customer_input + external_input evidence, with deliberate-break tests (control chain)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import customer_input as ci
from aios.adapters.erp.mock import db
from aios.common import clock, context
from aios.evidence import chain
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
CASE = "CASE-1"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    lines = json.dumps([{"product_id": "P-CN-0401", "qty": 100}])
    with closing(db.connect_readwrite()) as con, con:
        con.execute(
            "INSERT INTO quotations VALUES ('Q-1', ?, 'C-1001', ?, 'NET30', '2026-12-31', 'issued')",
            (CASE, lines),
        )
    with clock.use_clock(clock.FixedClock(datetime(2026, 12, 10, 8, 0, tzinfo=UTC))):
        yield tmp_path


def _source(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"type": "demo_operator", "entered_by": "Amy", "transaction_id": "T-1"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _call(fields: dict[str, Any] | None = None, source: dict[str, Any] | None = None, type_: Any = "accept_quote") -> dict[str, Any]:
    return ci.record_customer_input(
        type_, {"quotation_id": "Q-1"} if fields is None else fields, _source() if source is None else source
    )


def _rows(table: str) -> list[tuple[Any, ...]]:
    with closing(db.connect_readonly()) as con:
        return con.execute(f"SELECT * FROM {table}").fetchall()


def _status() -> str:
    with closing(db.connect_readonly()) as con:
        return str(con.execute("SELECT status FROM quotations WHERE id='Q-1'").fetchone()[0])


def _inputs() -> list[dict[str, Any]]:
    return chain.read(CASE, kinds=["external_input"])


# ---- scenarios, written so a break test can re-run them against a weakened module ----


def scenario_full_input() -> None:
    result = _call()
    assert "error" not in result, result
    rows = _rows("events")
    assert len(rows) == 1
    assert rows[0][1] == "customer.accepted_quote"
    source = json.loads(rows[0][7])
    assert {"type", "entered_by", "entered_at", "transaction_id", "evidence_ref"} <= set(source)
    assert set(source["entered_at"]) == {"simulated", "real"}
    assert source["entered_at"]["simulated"] == "2026-12-10T08:00:00.000000Z"
    assert source["transaction_id"] == "T-1" and source["type"] == "demo_operator"
    records = _inputs()
    assert len(records) == 1 and records[0]["data"]["transaction_id"] == "T-1"
    assert chain.verify(CASE).ok
    assert _status() == "accepted"


def test_full_input_writes_event_and_evidence(erp):
    scenario_full_input()
