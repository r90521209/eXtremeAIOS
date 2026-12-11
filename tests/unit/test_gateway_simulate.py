"""``simulate_action`` after the pre-checks (XAIOS-92, gateway.md section 2 steps 3 to 9).

The engine is exercised with a test-double action module for ``quote.issue`` (installed in
``sys.modules``) and a double ERP adapter; the configuration is the repository's, the tracker,
evidence and store live in ``tmp_path``. ``tests/unit/test_gateway_simulate_erp.py`` runs the real
``create_quotation`` preview once against the mock ERP.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.evidence import chain
from aios.gateway import engine
from aios.gateway.actions import InvariantResult

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTION = "quote.issue"
MODULE = "aios.gateway.actions.quote_issue"
INVARIANTS = ["customer_active", "products_exist", "list_price_basis", "payment_terms_allowed", "validity_window"]
PAYLOAD = {
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 100}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}
SMALL = {"amount_twd": Decimal(500000), "discount_pct": Decimal(5), "margin_pct": Decimal(30)}
BIG = {"amount_twd": Decimal(2000000), "discount_pct": Decimal(5), "margin_pct": Decimal(30)}


class Double:
    """The test-double action module of quote.issue; every call is recorded."""

    def __init__(self) -> None:
        self.derived: Any = dict(SMALL)
        self.results: Any = [InvariantResult(name, True) for name in INVARIANTS]
        self.derive_error: Exception | None = None
        self.check_error: Exception | None = None
        self.calls: list[tuple[str, Any]] = []
        self.mutate = False

    def derive(self, payload: dict[str, Any], erp: Any, rules: Any) -> Any:
        self.calls.append(("derive", payload))
        if self.mutate:
            payload["customer_id"] = "C-HACKED"
        if self.derive_error:
            raise self.derive_error
        return self.derived

    def check_invariants(self, payload: Any, derived: Any, erp: Any, rules: Any) -> Any:
        self.calls.append(("check_invariants", derived))
        if self.check_error:
            raise self.check_error
        return self.results


class FakeErp:
    """The ERP adapter double: records previews; ``outcome`` may raise."""

    def __init__(self) -> None:
        self.previews: list[dict[str, Any]] = []
        self.outcome: Callable[[], Any] | None = None

    def preview(self, erp_op: str, payload: Any, derived: Any, *, case_id: str) -> dict[str, Any]:
        self.previews.append({"erp_op": erp_op, "payload": payload, "derived": derived, "case_id": case_id})
        if self.outcome is not None:
            return self.outcome()
        return {"document_type": "quotation", "document_id": "PREVIEW"}


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter

    def get_item(self, item_id: str) -> dict[str, Any]:
        return {"item": self.adapter.get(item_id), "comments": []}


class Env:
    def __init__(self, data_dir: Path, ticking: clock.FixedClock, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data_dir = data_dir
        self.clock = ticking
        self.monkeypatch = monkeypatch
        self.adapter = LocalTrackerAdapter()
        self.erp = FakeErp()
        self.double = Double()
        self.install(self.double)
        self.gateway = engine.start(erp=self.erp, tracker=Tracker(self.adapter))
        self.case_id = self.adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
        lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
        self.step_id = self.adapter.create(
            "step",
            {"case_id": self.case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
             "status": "in_progress", "lease": lease},
            "s",
        ).item["id"]

    def install(self, double: Double | None) -> None:
        if double is None:
            self.monkeypatch.delitem(sys.modules, MODULE, raising=False)
            self.monkeypatch.setitem(sys.modules, MODULE, None)  # import raises ModuleNotFoundError
            return
        module = types.ModuleType(MODULE)
        module.derive = double.derive
        module.check_invariants = double.check_invariants
        module.verify = lambda *a: None
        self.monkeypatch.setitem(sys.modules, MODULE, module)

    def args(self, **changes: Any) -> dict[str, Any]:
        return {
            "actor": SALES,
            "run_id": "run-arg",
            "case_id": self.case_id,
            "step_item_id": self.step_id,
            "action_type": ACTION,
            "payload": json.loads(json.dumps(PAYLOAD)),
            **changes,
        }

    def simulate(self, **changes: Any) -> dict[str, Any]:
        return self.gateway.simulate_action(**self.args(**changes))

    def records(self) -> list[dict[str, Any]]:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            return [json.loads(r[0]) for r in db.execute("SELECT record FROM action_requests ORDER BY rowid")]
        finally:
            db.close()

    def evidence(self, *kinds: str) -> list[dict[str, Any]]:
        return chain.read(self.case_id, kinds=list(kinds) or None)

    def gate(self, **gate: Any) -> None:
        self.monkeypatch.setitem(self.gateway.approvals["gates"], ACTION, gate)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    with clock.use_clock(clock.FixedClock(NOW)) as ticking:
        yield Env(tmp_path / TENANT, ticking, monkeypatch)
    context._reset_for_tests()


# --- all checks pass ----------------------------------------------------------------------
def test_everything_passes_creates_a_simulated_record(env):
    result = env.simulate()
    assert set(result) == {"action_id", "state", "payload_hash", "derived", "invariant_results",
                           "approval_required", "approval_reason", "effect_preview"}
    assert result["state"] == "simulated"
    assert result["derived"] == {"amount_twd": "500000", "discount_pct": "5", "margin_pct": "30"}
    assert [r["id"] for r in result["invariant_results"]] == INVARIANTS
    assert all(r["passed"] for r in result["invariant_results"])
    assert result["approval_required"] is False and result["approval_reason"] == []
    assert result["effect_preview"] == {"document_type": "quotation", "document_id": "PREVIEW"}
    (record,) = env.records()
    assert record["action_id"] == result["action_id"]
    assert record["state"] == "simulated"
    assert (record["actor"], record["run_id"], record["case_id"], record["step_item_id"]) == (
        SALES, "run-arg", env.case_id, env.step_id)
    assert record["policy_version"] == env.gateway.approvals["policy_version"]
    assert record["gate"]["mode"] == "conditional" and record["gate"]["approval_required"] is False
    assert record["gate"]["autonomy_level"] == 3
    for field in ("approval", "execution", "verification"):
        assert field not in record
    assert record["derived"] == result["derived"] and record["invariant_results"] == result["invariant_results"]


# --- derived facts come from the gateway --------------------------------------------------
def test_a_wrong_amount_from_the_agent_does_not_replace_the_derived_one(env):
    env.double.derived = dict(BIG)
    payload = {**PAYLOAD, "amount_twd": 10, "total_twd": 10}
    result = env.simulate(payload=payload)
    assert Decimal(result["derived"]["amount_twd"]) == Decimal(2000000)
    assert env.records()[0]["derived"]["amount_twd"] == "2000000"
    assert result["approval_required"] is True
    assert any("derived.amount_twd" in reason for reason in result["approval_reason"])
    assert env.erp.previews[0]["derived"]["amount_twd"] == Decimal(2000000)
