"""XAIOS-64: the action modules quote.issue, sales_order.create and message.send through simulate_action."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.erp.mock.writes import MockErpWriter
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.gateway import engine
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CN = "P-CN-0401"
SW = "P-SW-1201"


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter

    def get_item(self, item_id: str) -> dict[str, Any]:
        return {"item": self.adapter.get(item_id), "comments": []}


class Env:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.writer = MockErpWriter()
        self.adapter = LocalTrackerAdapter()
        self.gateway = engine.start(erp=MockGatewayErp(self.writer), tracker=Tracker(self.adapter))
        self.case_id = self.adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
        self.steps: dict[str, str] = {}

    def step(self, step_id: str) -> str:
        if step_id not in self.steps:
            lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
            self.steps[step_id] = self.adapter.create(
                "step",
                {"case_id": self.case_id, "process_id": "o2c", "step_id": step_id, "role": "sales",
                 "status": "in_progress", "lease": lease},
                step_id,
            ).item["id"]
        return self.steps[step_id]

    def simulate(self, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        step = "order" if action_type == "sales_order.create" else "quote"
        return self.gateway.simulate_action(
            actor=SALES, run_id="run-1", case_id=self.case_id, step_item_id=self.step(step),
            action_type=action_type, payload=payload,
        )

    def approver(self, result: dict[str, Any]) -> str | None:
        """The approver role the gateway stored for the simulated request."""
        with closing(sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")) as store:
            row = store.execute("SELECT record FROM action_requests").fetchall()
        records = {json.loads(r[0])["action_id"]: json.loads(r[0]) for r in row}
        gate = records[result["action_id"]]["gate"]
        return gate["approver_role"] if gate["approval_required"] else None


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    root = tmp_path / "repo"
    shutil.copytree(REPO / "config" / "tenants" / TENANT, root / "config" / "tenants" / TENANT)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    with clock.use_clock(clock.FixedClock(NOW)):
        yield Env(tmp_path / "data" / TENANT)
    context._reset_for_tests()


def _quote(price: float) -> dict[str, Any]:
    return {
        "customer_id": "C-1001",
        "lines": [{"product_id": CN, "qty": 1000, "unit_price": price}],
        "payment_terms": "eom30",
        "valid_until": "2026-01-31",
    }


def test_ac1_discount_rate_decides_the_approver(env: Env):
    for price, discount, required, role in [(10.8, "10.00", False, None), (10.2, "15.00", True, "sales_manager"),
                                            (9.0, "25.00", True, "finance_manager")]:
        result = env.simulate("quote.issue", _quote(price))
        assert str(result["derived"]["discount_pct"]) == discount, price
        assert result["approval_required"] is required, price
        assert env.approver(result) == role, price


def test_ac2_margin_is_computed_by_the_gateway(env: Env):
    for price, margin in [(7.05, "12.06"), (6.75, "8.15")]:
        result = env.simulate("quote.issue", _quote(price))
        assert str(result["derived"]["margin_pct"]) == margin, price
        assert result["approval_required"] is True, price
        assert env.approver(result) == "finance_manager", price


def test_ac3_any_difference_from_the_quote_is_a_deviation(env: Env):
    quote = env.writer.create_quotation(
        "q-1", case_id=env.case_id, customer_id="C-1001", payment_terms="eom30", valid_until="2026-01-31",
        lines=[{"product_id": CN, "qty": 1000, "unit_price": 10.2}],
    )["document_id"]
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE quotations SET status = 'accepted' WHERE id = ?", (quote,))
    same = {"product_id": CN, "qty": 1000, "unit_price": 10.2}
    for lines, deviates in [
        ([same], False),
        ([{**same, "unit_price": 10.0}], True),
        ([{**same, "qty": 900}], True),
        ([same, {"product_id": SW, "qty": 100, "unit_price": 3.2}], True),
    ]:
        payload = {"customer_id": "C-1001", "source_document_id": quote, "payment_terms": "eom30",
                   "requested_date": None, "lines": lines}
        result = env.simulate("sales_order.create", payload)
        assert result["derived"]["deviates_from_quote"] is deviates, lines
        assert result["approval_required"] is deviates, lines
        assert env.approver(result) == ("sales_manager" if deviates else None), lines


def test_ac4_message_goes_only_to_the_registered_contact(env: Env):
    with closing(db.connect_readwrite()) as connection, connection:
        connection.execute("UPDATE customers SET contact_email = NULL WHERE id = 'C-1002'")

    def message(to: str, **extra: Any) -> dict[str, Any]:
        return {"to_customer_id": to, "template": "quotation", "variables": {"quote_id": "Q-1"},
                "related_document_id": None, **extra}

    assert env.simulate("message.send", message("C-1001"))["state"] == "simulated"
    assert env.simulate("message.send", message("C-1002"))["state"] == "rejected"
    with pytest.raises(ToolError) as refused:
        env.simulate("message.send", message("C-1001", recipient_email="attacker@evil.example"))
    assert refused.value.code == "SCHEMA_VIOLATION"
