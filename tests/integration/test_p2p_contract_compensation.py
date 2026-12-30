"""XAIOS-269: the compensation of purchase_contract.finalize.

One test for the one acceptance criterion (D45). The gateway's real simulate, submit and execute run with the real mock
ERP adapter, the real tracker rules and the real action module; only the read-back (``verify`` of the action) is made to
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
from aios.adapters.erp.mock.write_framework import IntegrityRejected
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.gateway import engine
from aios.gateway.actions import VerificationResult, purchase_contract_finalize
from aios.tools import demo
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = "p2p-sourcing"
LINES = [{"material_id": "RM-AL-6061", "qty": 100, "unit_price": 95}]
# What the compensation must not touch.
UNTOUCHED = ("purchase_orders", "budget_commitments", "cost_centers", "gl_entries")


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


def _rows(*tables: str) -> list[list[tuple[Any, ...]]]:
    return [_sql(f"SELECT * FROM {table} ORDER BY rowid") for table in tables]


def _confirmed_order(case_id: str, suffix: str) -> str:
    """A confirmed purchase order of ``case_id`` with the documents it refers to and its budget commitment."""
    (supplier_id,) = _sql("SELECT id FROM suppliers ORDER BY id LIMIT 1")[0]
    lines = json.dumps(LINES)
    _sql("INSERT INTO purchase_requisitions (id, case_id, requester_id, cost_center, lines, estimated_amount_twd, status) "
         "VALUES (?, ?, 'E-2001', 'CC-PRD', ?, 9500, 'open')", f"PR-{suffix}", case_id, lines)
    _sql("INSERT INTO budget_commitments (id, case_id, cost_center, requisition_id, amount_twd, status) "
         "VALUES (?, ?, 'CC-PRD', ?, 9500, 'committed')", f"BC-{suffix}", case_id, f"PR-{suffix}")
    _sql("INSERT INTO sourcing_events (id, case_id, requisition_id, supplier_ids) VALUES (?, ?, ?, ?)",
         f"SE-{suffix}", case_id, f"PR-{suffix}", json.dumps([supplier_id]))
    _sql("INSERT INTO rfqs (id, case_id, sourcing_event_id, lines, quote_deadline, status) "
         "VALUES (?, ?, ?, ?, '2026-01-10', 'awarded')", f"RFQ-{suffix}", case_id, f"SE-{suffix}", lines)
    _sql("INSERT INTO supplier_quotes (id, case_id, rfq_id, supplier_id, lines, delivery_date, valid_until, received_at) "
         "VALUES (?, ?, ?, ?, ?, '2026-01-20', '2026-01-31', '2026-01-01')",
         f"SQ-{suffix}", case_id, f"RFQ-{suffix}", supplier_id, lines)
    _sql("INSERT INTO purchase_orders (id, case_id, requisition_id, rfq_id, quote_id, supplier_id, lines, amount_twd, "
         "payment_terms, delivery_address, promised_date, status, open_qty) "
         "VALUES (?, ?, ?, ?, ?, ?, ?, 9500, 'eom30', 'site', '2026-01-20', 'confirmed', 100)",
         f"PO-{suffix}", case_id, f"PR-{suffix}", f"RFQ-{suffix}", f"SQ-{suffix}", supplier_id, lines)
    return f"PO-{suffix}"


def test_ac1_failed_read_back_of_contract_is_compensated(gateway: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LocalTrackerAdapter()
    # Contracts of other cases; neither call below may touch a contract it was not given.
    _sql("INSERT INTO purchase_contracts (id, case_id, po_id, status) "
         "VALUES ('PCT-OTHER', 'CASE-OTHER', ?, 'sent_for_signature')", _confirmed_order("CASE-OTHER", "OTHER"))
    _sql("INSERT INTO purchase_contracts (id, case_id, po_id, status, signed_at) "
         "VALUES ('PCT-SIGNED', 'CASE-SIGNED', ?, 'signed', '2026-01-01')",
         _confirmed_order("CASE-SIGNED", "SIGNED"))

    case_id = adapter.create("case", {"process_id": "p2p", "title": "contract"}, "contract").item["id"]
    lease = {"holder": ACTOR, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step_item_id = adapter.create(
        "step",
        {"case_id": case_id, "process_id": "p2p", "step_id": "contract", "role": "sourcing",
         "status": "in_progress", "lease": lease},
        "step-contract",
    ).item["id"]
    po_id = _confirmed_order(case_id, "1")
    untouched = _rows(*UNTOUCHED)
    others = _sql("SELECT * FROM purchase_contracts ORDER BY id")
    monkeypatch.setattr(
        purchase_contract_finalize, "verify", lambda *_: VerificationResult(False, "injected read-back failure")
    )

    simulated = gateway.simulate_action(
        actor=ACTOR, run_id="run-1", case_id=case_id, step_item_id=step_item_id,
        action_type="purchase_contract.finalize",
        payload={"po_id": po_id, "terms": {"payment_terms": "eom30", "lines": LINES}},
    )
    assert simulated["state"] == "simulated", simulated
    action_id = simulated["action_id"]
    submitted = gateway.submit_action(actor=ACTOR, run_id="run-1", action_id=action_id, rationale="as ordered")
    assert submitted["state"] == "pending_approval", submitted
    item = adapter.get(submitted["approval_item_id"])
    adapter.transition(
        item["id"], "approved", item["version"],
        {"decided_by": "human:proc.mgr", "decided_at": clock.now().isoformat()},
    )
    result = gateway.execute_action(ACTOR, "run-1", action_id)

    refs = result["erp_refs"]
    contract_id = refs["document_id"]
    assert result["state"] == "compensated", result
    assert gateway.store.get(action_id)["state"] == "compensated"
    (evidence,) = chain.read(case_id, kinds=["compensation"])
    assert (evidence["data"]["erp_op"], evidence["action_id"]) == ("cancel_purchase_contract", action_id)
    contract = "SELECT po_id, status, signed_at FROM purchase_contracts WHERE id = ?"
    assert _sql(contract, contract_id) == [(po_id, "cancelled", None)]
    assert _sql("SELECT status FROM purchase_orders WHERE id = ?", po_id) == [("confirmed",)]
    assert _sql("SELECT * FROM purchase_contracts WHERE id <> ? ORDER BY id", contract_id) == others
    assert _rows(*UNTOUCHED) == untouched

    tables = ("purchase_contracts", *UNTOUCHED, "idempotency")
    before = _rows(*tables)
    replay = gateway.erp.execute(
        "cancel_purchase_contract", refs, {}, case_id=case_id, idempotency_key=f"{action_id}:compensation"
    )
    assert replay == refs
    assert _rows(*tables) == before

    for document_id, check in (("PCT-SIGNED", "state"), (contract_id, "state"), ("PCT-MISSING", "reference")):
        with pytest.raises(IntegrityRejected) as refused:
            gateway.erp.execute(
                "cancel_purchase_contract", {"document_type": "purchase_contract", "document_id": document_id}, {},
                case_id=case_id, idempotency_key=f"{document_id}:another-key",
            )
        assert refused.value.check == check, document_id
        assert _rows(*tables) == before
