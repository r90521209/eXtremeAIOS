"""XAIOS-243: the compensations of payment.apply, invoice.issue, stock.reserve, credit.decide and sales_order.create.

One test for the one acceptance criterion (D45). The shipped and invoiced order, the gateway and the real mock ERP
adapter are those of ``test_locked_period``; only the read-back of payment.apply is made to fail. Everything is in
``tmp_path``.
"""

from __future__ import annotations

from typing import Any

import pytest
from aios.adapters.erp.mock import read_tools
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.gateway.actions import VerificationResult, payment_apply
from test_locked_period import LINES, MONTH, _dump, _sql, _World, world  # noqa: F401 - world is a fixture

ACTOR = "o2c-cash"


def _amounts(invoice_id: str) -> list[tuple[Any, ...]]:
    return _sql(
        "SELECT a.open_twd, b.unapplied_twd, (SELECT COUNT(*) FROM payment_applications WHERE invoice_id = a.invoice_id) "
        "FROM ar_items a, bank_receipts b WHERE a.invoice_id = ? AND b.id = 'BR-1'", invoice_id
    )


def test_ac1_a_payment_whose_read_back_fails_and_the_other_o2c_documents_are_really_compensated(
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, case_id = world.gateway, world.cases["o2c"]
    invoice_id = world.payloads["payment.apply"]["invoice_id"]
    before = _amounts(invoice_id)
    assert before == [(126.0, 126.0, 0)]
    seen: list[Any] = []

    def fail(*_: Any) -> VerificationResult:
        seen.extend(_amounts(invoice_id))
        return VerificationResult(False, "injected")

    monkeypatch.setattr(payment_apply, "verify", fail)
    action_id = world.simulate("payment.apply")["action_id"]
    submitted = gateway.submit_action(actor=ACTOR, run_id="run-1", action_id=action_id, rationale="bank receipt")
    adapter = LocalTrackerAdapter()
    item = adapter.get(submitted["approval_item_id"])
    adapter.transition(
        item["id"], "approved", item["version"],
        {"decided_by": "human:fin.mgr", "decided_at": clock.now().isoformat()},
    )
    result = gateway.execute_action(ACTOR, "run-1", action_id)

    assert seen == [(0.0, 0.0, 1)]  # the payment really was applied
    assert result["state"] == "compensated" == gateway.store.get(action_id)["state"]
    assert _amounts(invoice_id) == before
    journal = _sql("SELECT account_id, debit, credit, reference_id, period FROM gl_entries ORDER BY rowid")
    assert journal == [
        ("1101", 126.0, 0.0, "BR-1", MONTH), ("1191", 0.0, 126.0, "BR-1", MONTH),
        ("1101", 0.0, 126.0, "BR-1", MONTH), ("1191", 126.0, 0.0, "BR-1", MONTH),
    ]

    def undo(action_type: str, document_id: str, key: str) -> Any:
        operation = gateway.actions[action_type]["compensation"]
        return gateway.erp.execute(operation, {"document_id": document_id}, {}, case_id=case_id, idempotency_key=key)

    everything = _dump()
    undo("payment.apply", invoice_id, f"{action_id}:compensation")
    assert _dump() == everything

    # The other four are wired too, and really undo their write. First the invoice, which then is nothing to post.
    def unposted() -> int:
        return read_tools.get_subledger_summary("receivables", MONTH, "E-TW01")["unposted_documents"]

    assert unposted() == 1
    undo("invoice.issue", invoice_id, "credit-note")
    assert _sql("SELECT i.status, a.open_twd FROM invoices i JOIN ar_items a ON a.invoice_id = i.id") == [("credited", 0.0)]
    assert unposted() == 0

    def write(operation: str, **arguments: Any) -> str:
        return str(getattr(world.writer, operation)(f"2-{operation}", case_id=case_id, **arguments)["document_id"])

    quote_id = write("create_quotation", customer_id="C-1001", lines=LINES, payment_terms="eom30",
                     valid_until="2026-12-31")
    _sql("UPDATE quotations SET status = 'accepted' WHERE id = ?", quote_id)
    order_id = write("create_sales_order", customer_id="C-1001", source_document_id=quote_id, lines=LINES,
                     payment_terms="eom30")
    write("set_order_credit_status", order_id=order_id, credit_status="released")
    stock = _sql("SELECT * FROM inventory ORDER BY product_id")
    write("reserve_stock", order_id=order_id, lines=LINES)
    assert _sql("SELECT * FROM inventory ORDER BY product_id") != stock

    undo("stock.reserve", order_id, "release")
    assert _sql("SELECT * FROM inventory ORDER BY product_id") == stock
    assert _sql("SELECT 1 FROM reservations WHERE order_id = ?", order_id) == []
    for action_type, state in (
        ("credit.decide", ("open", "credit_hold")), ("sales_order.create", ("cancelled", "credit_hold")),
    ):
        undo(action_type, order_id, action_type)
        assert _sql("SELECT status, credit_status FROM sales_orders WHERE id = ?", order_id) == [state]
