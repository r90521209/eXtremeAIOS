"""XAIOS-266: the compensations of contract.finalize and production_order.create.

One test per acceptance criterion (D45). The gateway's real simulate, submit and execute run with the real mock ERP
adapter, the real tracker rules and the real action modules; only the read-back (``verify`` of the action) is made to
fail. Everything lives in ``tmp_path``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.gateway import engine
from aios.gateway.actions import (
    VerificationResult,
    contract_finalize,
    production_order_create,
)
from aios.tools import demo
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
PRODUCT = "P-SW-1201"
LINES = [{"product_id": PRODUCT, "qty": 30000}]
QUOTE_LINES = [{**LINES[0], "unit_price": 2.7}]
# action type: (step, actor, role, ERP table, compensation)
ACTIONS = {
    "contract.finalize": ("contract", "o2c-sales", "sales", "contracts", "cancel_contract"),
    "production_order.create": (
        "fulfillment", "o2c-fulfillment", "fulfillment", "production_orders", "cancel_production_order",
    ),
}
MODULES = {"contract.finalize": contract_finalize, "production_order.create": production_order_create}


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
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
        adapter = LocalTrackerAdapter()
        config = load_for_service()
        rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)
        yield engine.start(erp=MockGatewayErp(), tracker=rules)
    context._reset_for_tests()


def _sql(statement: str, *values: Any) -> list[tuple[Any, ...]]:
    with closing(db.connect_readwrite()) as connection, connection:
        return [tuple(row) for row in connection.execute(statement, values).fetchall()]


def _row(table: str, document_id: str) -> tuple[Any, ...]:
    (row,) = _sql(f"SELECT * FROM {table} WHERE id = ?", document_id)
    return row


def _status(table: str, document_id: str) -> str:
    return _sql(f"SELECT status FROM {table} WHERE id = ?", document_id)[0][0]


def _execute_with_failed_read_back(
    gateway: Any, monkeypatch: pytest.MonkeyPatch, action_type: str, before_compensation: str | None = None
) -> dict[str, Any]:
    """Simulate, submit, approve where asked, and execute ``action_type``; the read-back of the write fails.

    ``before_compensation`` is SQL run on the written document from within the read-back, so after the write and
    before the compensation; ``row`` in the answer is the document as that SQL left it (else None).
    """
    step_name, actor, role, table, _ = ACTIONS[action_type]
    adapter = LocalTrackerAdapter()
    case_id = adapter.create("case", {"process_id": "o2c", "title": step_name}, step_name).item["id"]
    lease = {"holder": actor, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step_item_id = adapter.create(
        "step",
        {"case_id": case_id, "process_id": "o2c", "step_id": step_name, "role": role, "status": "in_progress",
         "lease": lease},
        f"step-{step_name}",
    ).item["id"]
    _sql(
        "INSERT INTO quotations (id, case_id, customer_id, lines, payment_terms, valid_until, status) "
        "VALUES (?, ?, 'C-1001', json(?), 'eom30', '2026-01-31', 'accepted')",
        f"Q-{step_name}", case_id, json.dumps(QUOTE_LINES),
    )
    if action_type == "contract.finalize":
        payload: dict[str, Any] = {
            "quote_id": f"Q-{step_name}", "customer_id": "C-1001",
            "terms": {"payment_terms": "eom30", "lines": QUOTE_LINES},
        }
    else:
        _sql(
            "INSERT INTO sales_orders (id, case_id, customer_id, lines, credit_status, status) "
            "VALUES ('SO-1', ?, 'C-1001', json(?), 'released', 'open')",
            case_id, json.dumps(QUOTE_LINES),
        )
        payload = {"order_id": "SO-1", "lines": LINES, "due_date": "2026-01-15"}
    moved: list[tuple[Any, ...]] = []

    def failed_read_back(payload: Any, derived: Any, erp_refs: Any, erp: Any) -> VerificationResult:
        if before_compensation is not None:
            _sql(before_compensation, erp_refs["document_id"])
            moved.append(_row(table, erp_refs["document_id"]))
        return VerificationResult(False, "injected read-back failure")

    monkeypatch.setattr(MODULES[action_type], "verify", failed_read_back)
    simulated = gateway.simulate_action(
        actor=actor, run_id="run-1", case_id=case_id, step_item_id=step_item_id, action_type=action_type,
        payload=payload,
    )
    assert simulated["state"] == "simulated", simulated
    action_id = simulated["action_id"]
    submitted = gateway.submit_action(actor=actor, run_id="run-1", action_id=action_id, rationale="as ordered")
    if submitted["state"] == "pending_approval":
        item = adapter.get(submitted["approval_item_id"])
        adapter.transition(
            item["id"], "approved", item["version"],
            {"decided_by": "human:sales.mgr", "decided_at": clock.now().isoformat()},
        )
    result = gateway.execute_action(actor, "run-1", action_id)
    return {"case_id": case_id, "action_id": action_id, "result": result, "table": table,
            "row": moved[0] if moved else None}


def test_ac1_failed_read_back_cancels_the_document(gateway: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # Live documents of another case; a compensation must leave them alone.
    _sql("INSERT INTO quotations (id, case_id, customer_id, status) VALUES ('Q-OTHER', 'CASE-OTHER', 'C-1001', 'accepted')")
    _sql("INSERT INTO sales_orders (id, case_id, customer_id, status) VALUES ('SO-OTHER', 'CASE-OTHER', 'C-1001', 'open')")
    _sql("INSERT INTO contracts (id, case_id, quote_id, status) "
         "VALUES ('OTHER', 'CASE-OTHER', 'Q-OTHER', 'sent_for_signature')")
    _sql("INSERT INTO production_orders (id, case_id, order_id, lines, due_date, status) "
         "VALUES ('OTHER', 'CASE-OTHER', 'SO-OTHER', '[]', '2026-01-15', 'released')")
    for action_type, (*_, operation) in ACTIONS.items():
        stock = _sql("SELECT * FROM inventory ORDER BY product_id")
        other = _row(ACTIONS[action_type][3], "OTHER")
        done =_execute_with_failed_read_back(gateway, monkeypatch, action_type)
        action_id, table = done["action_id"], done["table"]
        refs = done["result"]["erp_refs"]
        assert done["result"]["state"] == "compensated", action_type
        assert gateway.store.get(action_id)["state"] == "compensated"
        (evidence,) = chain.read(done["case_id"], kinds=["compensation"])
        assert (evidence["data"]["erp_op"], evidence["action_id"]) == (operation, action_id)
        assert _status(table, refs["document_id"]) == "cancelled"
        assert _row(table, "OTHER") == other
        assert _sql("SELECT * FROM inventory ORDER BY product_id") == stock

        tables = (table, "inventory", "idempotency")
        before = [_sql(f"SELECT * FROM {name} ORDER BY rowid") for name in tables]
        gateway.erp.execute(
            operation, refs, {}, case_id=done["case_id"], idempotency_key=f"{action_id}:compensation"
        )
        assert [_sql(f"SELECT * FROM {name} ORDER BY rowid") for name in tables] == before, action_type


def test_ac2_signed_or_completed_document_is_not_cancelled(gateway: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    moves_on = {
        "contract.finalize": "UPDATE contracts SET status = 'signed', signed_at = '2026-01-01' WHERE id = ?",
        "production_order.create": "UPDATE production_orders SET status = 'completed' WHERE id = ?",
    }
    for action_type, (*_, operation) in ACTIONS.items():
        done = _execute_with_failed_read_back(gateway, monkeypatch, action_type, moves_on[action_type])
        action_id, table = done["action_id"], done["table"]
        assert done["result"]["state"] == "failed", action_type
        assert gateway.store.get(action_id)["state"] == "failed"
        # The compensation's own record; a failed compensation may also set off other exception records.
        (exception,) = [
            entry for entry in chain.read(done["case_id"], kinds=["exception"])
            if entry["data"].get("erp_op") == operation
        ]
        assert (exception["data"]["erp_op"], exception["data"]["code"], exception["action_id"]) == (
            operation, "IntegrityRejected", action_id,
        )
        assert chain.read(done["case_id"], kinds=["compensation"]) == []
        document_id = done["result"]["erp_refs"]["document_id"]
        assert _row(table, document_id) == done["row"], action_type
        assert _status(table, document_id) in ("signed", "completed")
