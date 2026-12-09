"""XAIOS-92: the real ``create_quotation`` preview through the gateway, against a temporary mock ERP.

Derive and invariants are test doubles (their real implementations are XAIOS-64); the ERP, the
tracker and the evidence are real and live in ``tmp_path``. Proves that a simulation changes no
business data: every ERP table including ``idempotency`` is the same afterwards.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.erp.mock.write_framework import DatabaseFailure
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine
from aios.tools import demo

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
MODULE = "aios.gateway.actions.quote_issue"
INVARIANTS = ["customer_active", "products_exist", "list_price_basis", "payment_terms_allowed", "validity_window"]
PAYLOAD = {
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 100}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter

    def get_item(self, item_id: str) -> dict[str, Any]:
        return {"item": self.adapter.get(item_id), "comments": []}


class World:
    def __init__(self, gateway: engine.Gateway, adapter: LocalTrackerAdapter, case_id: str, step_id: str) -> None:
        self.gateway, self.adapter, self.case_id, self.step_id = gateway, adapter, case_id, step_id

    def simulate(self, **payload: Any) -> dict[str, Any]:
        return self.gateway.simulate_action(
            actor=SALES, run_id="run-arg", case_id=self.case_id, step_item_id=self.step_id,
            action_type="quote.issue", payload={**PAYLOAD, **payload},
        )

    def tracker_state(self) -> list[dict[str, Any]]:
        return self.adapter.search()


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    module = types.ModuleType(MODULE)
    module.derive = lambda payload, erp, rules: {
        "amount_twd": Decimal(1200000), "discount_pct": Decimal(0), "margin_pct": Decimal(40)}
    module.check_invariants = lambda payload, derived, erp, rules: [
        {"id": name, "passed": True} for name in INVARIANTS]
    module.verify = lambda *a: None
    monkeypatch.setitem(sys.modules, MODULE, module)
    with clock.use_clock(clock.FixedClock(NOW)):
        adapter = LocalTrackerAdapter()
        gateway = engine.start(erp=MockGatewayErp(), tracker=Tracker(adapter))
        case_id = adapter.create("case", {"process_id": "o2c", "title": "c"}, "case").item["id"]
        lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
        step_id = adapter.create(
            "step",
            {"case_id": case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
             "status": "in_progress", "lease": lease},
            "step",
        ).item["id"]
        yield World(gateway, adapter, case_id, step_id)
    context._reset_for_tests()


def test_a_simulation_previews_the_quotation_and_changes_nothing_in_the_erp(world):
    before_erp = _dump()
    before_tracker = world.tracker_state()
    step_before = world.adapter.get(world.step_id)

    result = world.simulate()

    assert result["state"] == "simulated"
    preview = result["effect_preview"]
    assert preview["document_type"] == "quotation" and preview["document_id"] == "PREVIEW"
    (change,) = preview["changes"]
    assert change["table"] == "quotations" and change["action"] == "insert"
    assert change["row"]["case_id"] == world.case_id
    assert change["row"]["customer_id"] == "C-1001" and change["row"]["status"] == "issued"
    assert _dump() == before_erp  # every table, the idempotency table included
    assert world.tracker_state() == before_tracker  # no work item created or moved
    assert world.adapter.get(world.step_id) == step_before
    assert world.adapter.get(world.step_id)["status"] == "in_progress"
    assert not world.adapter.get(world.step_id).get("action_ids")
    assert result["approval_required"] is True  # 1,200,000 is above the threshold


def test_simulating_twice_still_leaves_the_erp_untouched(world):
    before = _dump()
    world.simulate()
    world.simulate()
    assert _dump() == before
    with closing(db.connect_readonly()) as connection:
        assert connection.execute("SELECT count(*) FROM quotations WHERE id = 'PREVIEW'").fetchone()[0] == 0


def test_the_case_id_of_the_preview_is_the_verified_one_not_the_payloads(world):
    result = world.simulate(case_id="CASE-OTHER")
    assert result["effect_preview"]["changes"][0]["row"]["case_id"] == world.case_id


def test_the_erp_refusing_the_data_rejects_the_simulation_with_its_reason(world):
    before = _dump()
    result = world.simulate(customer_id="C-1003")  # a prospect, not an active customer
    assert result["state"] == "rejected" and result["effect_preview"] == {}
    (erp,) = [r for r in result["invariant_results"] if r["id"] == "erp_preview"]
    assert erp["passed"] is False and "C-1003" in erp["detail"]
    (simulation,) = chain.read(world.case_id, kinds=["simulation"])
    assert simulation["data"]["erp_rejection"]["check"] == "state"
    assert json.dumps(result)  # plain JSON
    assert _dump() == before


def test_an_unusable_erp_database_is_erp_unavailable_and_creates_nothing(world, monkeypatch):
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise DatabaseFailure("database is locked")

    monkeypatch.setattr(world.gateway.erp._writer, "create_quotation", broken)
    with pytest.raises(ToolError) as caught:
        world.simulate()
    assert caught.value.code == "ERP_UNAVAILABLE"
    assert chain.read(world.case_id, kinds=["simulation", "policy_evaluation"]) == []


def test_an_operation_without_a_preview_is_refused_by_the_adapter(world):
    with pytest.raises(ValueError, match="no preview"):
        world.gateway.erp.preview("outbox_send", {}, {}, case_id=world.case_id)
