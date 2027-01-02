"""XAIOS-337 (D82): nothing posts into a locked accounting period.

One test per acceptance criterion (D45). The gateway's real simulate runs with the real mock ERP adapter, tracker rules
and action modules; the documents are written into the temporary ERP database and the period states into its
``periods`` table. The ERP clock stands in 2026-12 and every posting lands in that month. Everything lives in
``tmp_path``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import customer_input, db, writes, writes_p2p
from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.gateway import engine
from aios.tools import demo
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
MONTH, LATER = "2026-12", "2027-01"
NOW_MONTH = NOW.strftime("%Y-%m")  # the month of the process clock, which dates a confirmation without a clock row
LINES = [{"product_id": "P-CN-0401", "qty": 10, "unit_price": 12.0}]
PO_LINES = [{"material_id": "M-CU-01", "qty": 10, "unit_price": 5.0}]
# action type: (process, step, actor, role)
ACTIONS = {
    "revenue.recognize": ("o2c", "revenue_recognition", "o2c-accounting", "accounting"),
    "goods_receipt.post": ("p2p", "goods_receipt", "p2p-receiving", "receiving"),
    "ap.post": ("p2p", "accounts_payable", "p2p-payables", "payables"),
    "payment.apply": ("o2c", "collection", "o2c-cash", "cash"),
}


def _sql(statement: str, *values: Any) -> list[tuple[Any, ...]]:
    with closing(db.connect_readwrite()) as connection, connection:
        return [tuple(row) for row in connection.execute(statement, values).fetchall()]


def _dump() -> list[str]:
    with closing(db.connect_readonly()) as connection:
        return list(connection.iterdump())


def _periods(*rows: tuple[str, str]) -> None:
    """Make the parent's periods from 2026-11 on exactly ``rows`` of (period, status)."""
    _sql("DELETE FROM periods WHERE entity_id = 'E-TW01' AND period >= '2026-11'")
    for period, status in rows:
        _sql("INSERT INTO periods (period, entity_id, status) VALUES (?, 'E-TW01', ?)", period, status)


class _World:
    """One postable document per posting: a delivered invoice, a delivery note, a matched supplier invoice, a bank
    receipt and a sent bank payment; with the gateway, its cases and claimed steps."""

    def __init__(self) -> None:
        adapter = LocalTrackerAdapter()
        config = load_for_service()
        self.gateway = engine.start(
            erp=MockGatewayErp(), tracker=TrackerRules(adapter, roster=config.roster, processes=config.processes)
        )
        self.cases = {
            process: adapter.create("case", {"process_id": process, "title": process}, process).item["id"]
            for process in ("o2c", "p2p")
        }
        expires = (NOW + timedelta(minutes=20)).isoformat()
        self.steps = {
            action: adapter.create(
                "step",
                {"case_id": self.cases[process], "process_id": process, "step_id": step, "role": role,
                 "status": "in_progress", "lease": {"holder": actor, "run_id": "run-claim", "expires_at": expires}},
                f"step-{step}",
            ).item["id"]
            for action, (process, step, actor, role) in ACTIONS.items()
        }
        self.writer = writes_p2p.P2pErpWriter()
        _sql("UPDATE clock SET sim_time = '2026-12-15T00:00:00.000000Z' WHERE id = 1")
        invoice_id = self._invoice()
        self._purchase()
        _sql("INSERT INTO bank_receipts (id, payer, amount_twd, reference, unapplied_twd, received_at) "
             "VALUES ('BR-1', 'C-1001', 126, 'ref', 126, '2026-12-15T00:00:00Z')")
        self.payloads: dict[str, dict[str, Any]] = {
            "revenue.recognize": {"invoice_id": invoice_id, "period": MONTH},
            "goods_receipt.post": {"po_id": "PO-1", "delivery_note_id": "DN-1"},
            "ap.post": {"invoice_id": "SINV-1"},
            "payment.apply": {"receipt_id": "BR-1", "invoice_id": invoice_id, "amount_twd": 126},
        }
        case_id = {process: self.cases[process] for process in self.cases}
        self.writes: dict[str, tuple[str, dict[str, Any]]] = {
            "post_revenue_journal": (case_id["o2c"], {"invoice_id": invoice_id, "period": MONTH, "amount_twd": 120}),
            "post_goods_receipt": (case_id["p2p"], {"po_id": "PO-1", "delivery_note_id": "DN-1"}),
            "post_supplier_invoice": (case_id["p2p"], {"invoice_id": "SINV-1", "due_date": "2027-01-09"}),
            "apply_payment": (case_id["o2c"], {"receipt_id": "BR-1", "invoice_id": invoice_id, "amount_twd": 126}),
        }

    def _invoice(self) -> str:
        case_id = self.cases["o2c"]

        def write(key: str, operation: str, **arguments: Any) -> str:
            return str(getattr(self.writer, operation)(key, case_id=case_id, **arguments)["document_id"])

        quote_id = write("q", "create_quotation", customer_id="C-1001", lines=LINES, payment_terms="eom30",
                         valid_until="2026-12-31")
        _sql("UPDATE quotations SET status = 'accepted' WHERE id = ?", quote_id)
        order_id = write("o", "create_sales_order", customer_id="C-1001", source_document_id=quote_id, lines=LINES,
                         payment_terms="eom30")
        write("c", "set_order_credit_status", order_id=order_id, credit_status="released")
        write("r", "reserve_stock", order_id=order_id, lines=LINES)
        shipment_id = write("s", "release_shipment", order_id=order_id, lines=LINES, ship_to="Taipei")
        invoice_id = write("i", "issue_invoice", order_id=order_id, shipment_id=shipment_id,
                           subtotal_twd=Decimal(120), tax_twd=Decimal(6), total_twd=Decimal(126), due_date="2027-01-31")
        _sql("UPDATE shipments SET status = 'delivered' WHERE id = ?", shipment_id)
        return invoice_id

    def _purchase(self) -> None:
        case_id, lines = self.cases["p2p"], json.dumps(PO_LINES)
        _sql("UPDATE cost_centers SET committed_twd = committed_twd + 100 WHERE id = 'CC-PRD'")
        # Two orders' worth of chain: PO-1 waits for its receipt and its invoice; PO-2 has been paid (bank line due).
        for n in ("1", "2"):
            _sql("INSERT INTO purchase_requisitions (id, case_id, requester_id, cost_center, lines, "
                 "estimated_amount_twd, status) VALUES (?, ?, 'E-2001', 'CC-PRD', '[]', 50, 'open')", f"PR-{n}", case_id)
            _sql("INSERT INTO budget_commitments (id, case_id, cost_center, requisition_id, amount_twd, status) "
                 "VALUES (?, ?, 'CC-PRD', ?, 50, 'committed')", f"BC-{n}", case_id, f"PR-{n}")
            _sql("INSERT INTO sourcing_events (id, case_id, requisition_id, supplier_ids) "
                 "VALUES (?, ?, ?, '[\"S-3001\"]')", f"SE-{n}", case_id, f"PR-{n}")
            _sql("INSERT INTO rfqs (id, case_id, sourcing_event_id, lines, quote_deadline, status) "
                 "VALUES (?, ?, ?, '[]', '2026-12-10', 'awarded')", f"RFQ-{n}", case_id, f"SE-{n}")
            _sql("INSERT INTO supplier_quotes (id, case_id, rfq_id, supplier_id, lines, delivery_date, valid_until, "
                 "received_at) VALUES (?, ?, ?, 'S-3001', '[]', '2026-12-20', '2026-12-31', '2026-12-02')",
                 f"SQ-{n}", case_id, f"RFQ-{n}")
            _sql("INSERT INTO purchase_orders (id, case_id, requisition_id, rfq_id, quote_id, supplier_id, lines, "
                 "amount_twd, payment_terms, delivery_address, promised_date, status, open_qty) VALUES "
                 "(?, ?, ?, ?, ?, 'S-3001', ?, 50, 'net30', 'addr', '2026-12-20', 'confirmed', 10)",
                 f"PO-{n}", case_id, f"PR-{n}", f"RFQ-{n}", f"SQ-{n}", lines)
            _sql("INSERT INTO inbound_invoices (id, case_id, supplier_id, invoice_no, po_id, lines, net_twd, tax_twd, "
                 "gross_twd, invoice_date, bank_account, tax_id, registered) VALUES "
                 "(?, ?, 'S-3001', ?, ?, ?, 50, 2.5, 52.5, '2026-12-10', 'acct', 'tax', 1)",
                 f"IN-{n}", case_id, f"NO-{n}", f"PO-{n}", lines)
            _sql("INSERT INTO supplier_invoices (id, case_id, source_document_id, po_id, supplier_id, invoice_no, "
                 "lines, net_twd, tax_twd, total_twd, invoice_date, match_result, status) VALUES "
                 "(?, ?, ?, ?, 'S-3001', ?, ?, 50, 2.5, 52.5, '2026-12-10', '{\"matched\": true}', ?)",
                 f"SINV-{n}", case_id, f"IN-{n}", f"PO-{n}", f"NO-{n}", lines, "matched" if n == "1" else "posted")
        _sql("INSERT INTO delivery_notes (id, case_id, po_id, supplier_id, lines, delivered_at) VALUES "
             "('DN-1', ?, 'PO-1', 'S-3001', ?, '2026-12-14T00:00:00Z')", case_id, lines)
        _sql("INSERT INTO ap_items (id, case_id, invoice_id, supplier_id, original_twd, open_twd, due_date) VALUES "
             "('AP-2', ?, 'SINV-2', 'S-3001', 52.5, 52.5, '2027-01-09')", case_id)
        _sql("INSERT INTO payment_proposals (id, case_id, ap_item_id, supplier_id, amount_twd, bank_account, pay_date, "
             "status) VALUES ('PP-2', ?, 'AP-2', 'S-3001', 52.5, 'acct', '2026-12-15', 'executed')", case_id)
        _sql("INSERT INTO bank_payments (id, case_id, proposal_id, amount_twd, bank_account, status, sent_at) VALUES "
             "('BP-2', ?, 'PP-2', 52.5, 'acct', 'sent', '2026-12-15T00:00:00Z')", case_id)

    def simulate(self, action: str) -> dict[str, Any]:
        process, _, actor, _ = ACTIONS[action]
        return self.gateway.simulate_action(
            actor=actor, run_id="run-1", case_id=self.cases[process], step_item_id=self.steps[action],
            action_type=action, payload=self.payloads[action],
        )

    def post(self, key: str, operation: str) -> Any:
        case_id, arguments = self.writes[operation]
        return getattr(self.writer, operation)(key, case_id=case_id, **arguments)

    def confirm_payment(self, transaction_id: str = "bank-1") -> dict[str, Any]:
        """The bank's confirmation, an outside input that posts a journal of its own."""
        return customer_input.record_customer_input(
            "bank_confirmation",
            {"case_id": self.cases["p2p"], "payment_id": "BP-2", "amount_twd": "52.5"},
            {"type": "demo_operator", "entered_by": "tester", "transaction_id": transaction_id},
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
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
        yield _World()
    context._reset_for_tests()


def test_ac1_the_gateway_rejects_a_posting_into_a_locked_period(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _periods((MONTH, "locked"))
    before = _dump()

    for action in ACTIONS:
        result = world.simulate(action)
        assert result["state"] == "rejected", action
        failed = {r["id"]: r["detail"] for r in result["invariant_results"] if not r["passed"]}
        assert list(failed) == ["period_open"], (action, failed)
        assert f"period {MONTH}" in failed["period_open"] and "locked" in failed["period_open"], failed
    assert _dump() == before

    # A status that cannot be read is not an open period.
    _periods()
    monkeypatch.setattr(world.gateway.erp, "get_posting_status", lambda *a: {"error": {"code": "NOT_FOUND"}})
    for action in ACTIONS:
        result = world.simulate(action)
        assert result["state"] == "rejected", action
        assert [r["id"] for r in result["invariant_results"] if not r["passed"]] == ["period_open"], action


def test_ac2_the_erp_refuses_every_posting_into_a_locked_period(world: _World) -> None:
    for rows, reason in (
        (((MONTH, "locked"),), f"period {MONTH} of entity 'E-TW01' is locked"),
        (((LATER, "locked"),), f"the later period {LATER} is locked"),  # MONTH itself is not in the table
    ):
        _periods(*rows)
        before = _dump()
        for number, operation in enumerate(world.writes):
            with pytest.raises(writes.IntegrityRejected, match=reason):
                world.post(f"{rows[0][0]}-{number}", operation)
        refused = world.confirm_payment()["error"]
        assert refused["code"] == "INVALID_STATUS" and reason in refused["message"], refused
        assert _dump() == before

    # Without a clock row: the confirmation is dated by the process clock (NOW), the receipt by its delivery, the
    # payment by the system time, which the far later locked period covers whatever today is.
    _sql("DELETE FROM clock")
    _periods(("9999-12", "locked"))
    _sql("INSERT INTO periods (period, entity_id, status) VALUES (?, 'E-TW01', 'locked')", NOW_MONTH)
    before = _dump()
    for number, operation in enumerate(world.writes):
        with pytest.raises(writes.IntegrityRejected, match="locked"):
            world.post(f"no-clock-{number}", operation)
    refused = world.confirm_payment()["error"]
    assert refused["code"] == "INVALID_STATUS", refused
    assert f"period {NOW_MONTH} of entity 'E-TW01' is locked" in refused["message"], refused
    assert _dump() == before


def test_ac3_open_closing_and_unregistered_periods_take_the_postings(world: _World) -> None:
    earlier = ("2026-11", "locked")  # an earlier locked period blocks nothing
    for rows in ((earlier, (MONTH, "open")), (earlier, (MONTH, "closing")), (earlier,)):
        _periods(*rows)
        for action in ACTIONS:
            result = world.simulate(action)  # the invariants and, as its preview, the ERP write itself
            assert result["state"] == "simulated", (rows, action, result["invariant_results"])

    count = "SELECT COUNT(*) FROM gl_entries WHERE period = ?"
    ((before,),) = _sql(count, MONTH)
    for number, operation in enumerate(world.writes):
        world.post(f"post-{number}", operation)
    assert "error" not in world.confirm_payment()
    ((after,),) = _sql(count, MONTH)
    assert after - before == 3 + 2 + 3 + 2 + 2  # revenue, receipt, supplier invoice, receipt of money, bank

    # Without a clock row the confirmation still posts, into the open month of the process clock (NOW).
    _sql("DELETE FROM clock")
    _sql("INSERT INTO periods (period, entity_id, status) VALUES (?, 'E-TW01', 'open')", NOW_MONTH)
    _sql("UPDATE bank_payments SET status = 'sent', confirmed_at = NULL WHERE id = 'BP-2'")  # a second confirmation
    _sql("UPDATE ap_items SET open_twd = 52.5 WHERE id = 'AP-2'")
    confirmed = world.confirm_payment("bank-2")
    assert "error" not in confirmed, confirmed
    assert _sql(count, NOW_MONTH) == [(2,)]
