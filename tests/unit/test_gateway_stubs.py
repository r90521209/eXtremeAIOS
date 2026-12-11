"""Fail-closed stub actions of the unimplemented O2C actions (XAIOS-65): one test per acceptance criterion."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common.config import validate
from aios.common.errors import ERROR_CODES, ToolError
from aios.gateway import simulate
from test_gateway_simulate import NOW, FakeErp, env  # noqa: F401  (env is a fixture)

REPO = Path(__file__).resolve().parents[2]
STUBS = ["contract.finalize", "credit.decide", "stock.reserve", "production_order.create", "shipment.release",
         "invoice.issue", "payment.apply", "reconciliation.close", "revenue.recognize", "report.publish"]


class RecordingErp(FakeErp):
    """Any ERP call other than preview is recorded too."""

    def __init__(self) -> None:
        super().__init__()
        self.other: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        self.other.append(name)
        return lambda *a, **k: {}


def test_ac1_unimplemented_action_is_not_implemented_and_erp_untouched(env):  # noqa: F811
    erp = RecordingErp()
    env.gateway.erp = erp
    env.erp = erp
    lease = {"holder": "o2c-sales", "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step = env.adapter.create(
        "step",
        {"case_id": env.case_id, "process_id": "o2c", "step_id": "contract", "role": "sales",
         "status": "in_progress", "lease": lease},
        "s2",
    ).item["id"]
    payload = {"quote_id": "Q-1", "customer_id": "C-1001", "terms": "eom30"}
    with pytest.raises(ToolError) as caught:
        env.simulate(action_type="contract.finalize", step_item_id=step, payload=payload)
    assert caught.value.code == "NOT_IMPLEMENTED"
    assert erp.previews == [] and erp.other == []
    db = sqlite3.connect(env.data_dir / "gateway" / "actions.sqlite")
    try:
        assert db.execute("SELECT COUNT(*) FROM action_requests").fetchone()[0] == 0
    finally:
        db.close()


def test_ac2_every_stub_declares_all_derived_fields_and_invariants():
    catalog = yaml.safe_load((REPO / "config/processes/o2c/actions.yaml").read_text(encoding="utf-8"))
    actions = catalog.get("actions", catalog)
    for action_type in STUBS:
        module = simulate._load_module(action_type)
        for function in ("derive", "check_invariants", "verify"):
            assert callable(getattr(module, function))
        assert module.STUB is True
        assert list(module.DERIVED) == list(actions[action_type].get("derived", []))
        assert list(module.INVARIANTS) == [i["id"] for i in actions[action_type].get("invariants", [])]


def test_ac3_error_code_is_in_contract_and_registry_and_config_validates():
    contract = yaml.safe_load((REPO / "contracts/gateway.tools.yaml").read_text(encoding="utf-8"))
    tools = contract.get("tools", contract)
    assert "NOT_IMPLEMENTED" in tools["simulate_action"]["errors"]
    assert "NOT_IMPLEMENTED" in ERROR_CODES
    assert validate(REPO, None).errors == []
