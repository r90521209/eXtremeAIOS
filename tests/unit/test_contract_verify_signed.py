"""XAIOS-284: the read-back of contract.finalize and purchase_contract.finalize accepts a contract signed before resume.

One test per acceptance criterion (D45). The gateway's real simulate, submit and execute run with the real mock ERP
adapter, the real tracker rules and the real action modules. The gateway process is killed after the write (the
read-back dies), the document is changed in the ERP, and the gateway resumes the action. Everything lives in
``tmp_path``.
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
    purchase_contract_finalize,
)
from aios.tools import demo
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
QUOTE_LINES = [{"product_id": "P-SW-1201", "qty": 30000, "unit_price": 2.7}]
PO_LINES = [{"material_id": "M-1", "qty": 10, "unit_price": 5.0}]
# action type: (process, step, actor, role, ERP table, module)
ACTIONS = {
    "contract.finalize": ("o2c", "contract", "o2c-sales", "sales", "contracts", contract_finalize),
    "purchase_contract.finalize": (
        "p2p", "contract", "p2p-sourcing", "sourcing", "purchase_contracts", purchase_contract_finalize,
    ),
}


class _Killed(BaseException):
    """The gateway process dies: not an ``Exception``, so nothing records the outcome of the read-back."""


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


def _sql(statements: list[tuple[str, tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    with closing(db.connect_readwrite()) as connection, connection:
        rows: list[tuple[Any, ...]] = []
        for statement, values in statements:
            rows = [tuple(row) for row in connection.execute(statement, values).fetchall()]
        return rows


def _write_then_resume(gateway: Any, monkeypatch: pytest.MonkeyPatch, action_type: str, change: str) -> dict[str, Any]:
    """Execute ``action_type``, kill the gateway before the read-back, run ``change`` (SQL on the written contract)
    and resume the action; the answer holds the result of the resume and the contract's table."""
    process, step_name, actor, role, table, module = ACTIONS[action_type]
    adapter = LocalTrackerAdapter()
    case_id = adapter.create("case", {"process_id": process, "title": step_name}, step_name).item["id"]
    lease = {"holder": actor, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step_item_id = adapter.create(
        "step",
        {"case_id": case_id, "process_id": process, "step_id": step_name, "role": role, "status": "in_progress",
         "lease": lease},
        f"step-{step_name}",
    ).item["id"]
    if action_type == "contract.finalize":
        quotation = (
            "INSERT INTO quotations (id, case_id, customer_id, lines, payment_terms, valid_until, status) "
            "VALUES ('Q-1', ?, 'C-1001', json(?), 'eom30', '2026-01-31', 'accepted')"
        )
        _sql([(quotation, (case_id, json.dumps(QUOTE_LINES)))])
        payload: dict[str, Any] = {
            "quote_id": "Q-1", "customer_id": "C-1001", "terms": {"payment_terms": "eom30", "lines": QUOTE_LINES},
        }
    else:
        requisition = (
            "INSERT INTO purchase_requisitions (id, case_id, requester_id, cost_center, lines, estimated_amount_twd, "
            "status) VALUES ('PR-1', ?, 'E-2001', 'CC-PRD', '[]', 50, 'open')"
        )
        event = (
            "INSERT INTO sourcing_events (id, case_id, requisition_id, supplier_ids) "
            "VALUES ('SE-1', ?, 'PR-1', '[\"S-3001\"]')"
        )
        rfq = (
            "INSERT INTO rfqs (id, case_id, sourcing_event_id, lines, quote_deadline, status) "
            "VALUES ('RFQ-1', ?, 'SE-1', '[]', '2026-01-10', 'awarded')"
        )
        supplier_quote = (
            "INSERT INTO supplier_quotes (id, case_id, rfq_id, supplier_id, lines, delivery_date, valid_until, "
            "received_at) VALUES ('SQ-1', ?, 'RFQ-1', 'S-3001', '[]', '2026-02-01', '2026-01-31', '2026-01-02')"
        )
        order = (
            "INSERT INTO purchase_orders (id, case_id, requisition_id, rfq_id, quote_id, supplier_id, lines, "
            "amount_twd, payment_terms, delivery_address, promised_date, status, open_qty) "
            "VALUES ('PO-1', ?, 'PR-1', 'RFQ-1', 'SQ-1', 'S-3001', ?, 50, 'net30', 'addr', '2026-02-01', "
            "'confirmed', 10)"
        )
        _sql([
            (requisition, (case_id,)), (event, (case_id,)), (rfq, (case_id,)), (supplier_quote, (case_id,)),
            (order, (case_id, json.dumps(PO_LINES))),
        ])
        payload = {"po_id": "PO-1", "terms": {"payment_terms": "net30", "lines": PO_LINES}}
    verify = module.verify

    def killed(payload: Any, derived: Any, erp_refs: Any, erp: Any) -> VerificationResult:
        raise _Killed()

    monkeypatch.setattr(module, "verify", killed)
    simulated = gateway.simulate_action(
        actor=actor, run_id="run-1", case_id=case_id, step_item_id=step_item_id, action_type=action_type,
        payload=payload,
    )
    assert simulated["state"] == "simulated", json.dumps(simulated, default=str)
    action_id = simulated["action_id"]
    submitted = gateway.submit_action(actor=actor, run_id="run-1", action_id=action_id, rationale="as ordered")
    if submitted["state"] == "pending_approval":
        item = adapter.get(submitted["approval_item_id"])
        adapter.transition(
            item["id"], "approved", item["version"],
            {"decided_by": "human:proc.mgr" if process == "p2p" else "human:sales.mgr", "decided_at": clock.now().isoformat()},
        )
    with pytest.raises(_Killed):
        gateway.execute_action(actor, "run-1", action_id)
    assert gateway.store.get(action_id)["state"] == "executed"
    document_id = gateway.store.get(action_id)["execution"]["erp_refs"]["document_id"]
    _sql([(change.format(table=table), (document_id,))])
    monkeypatch.setattr(module, "verify", verify)
    result = gateway.execute_action(actor, "run-1", action_id)
    return {"case_id": case_id, "result": result, "table": table, "document_id": document_id}


@pytest.mark.parametrize("action_type", list(ACTIONS))
def test_ac1_a_contract_signed_before_the_read_back_is_verified(
    gateway: Any, monkeypatch: pytest.MonkeyPatch, action_type: str
) -> None:
    done = _write_then_resume(
        gateway, monkeypatch, action_type,
        "UPDATE {table} SET status = 'signed', signed_at = '2026-01-01' WHERE id = ?",
    )
    assert done["result"]["state"] == "verified", done["result"]
    assert done["result"]["verification"]["passed"] is True
    assert _sql([(f"SELECT status FROM {done['table']} WHERE id = ?", (done["document_id"],))]) == [("signed",)]
    assert chain.read(done["case_id"], kinds=["compensation"]) == []
    assert chain.read(done["case_id"], kinds=["exception"]) == []


def test_ac2_a_cancelled_contract_is_not_verified(gateway: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    done = _write_then_resume(
        gateway, monkeypatch, "contract.finalize", "UPDATE {table} SET status = 'cancelled' WHERE id = ?"
    )
    assert done["result"]["state"] != "verified", done["result"]
    assert done["result"]["verification"]["passed"] is False
