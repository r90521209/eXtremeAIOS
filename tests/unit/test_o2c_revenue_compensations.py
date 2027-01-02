"""XAIOS-232: the compensations of revenue.recognize, report.publish, reconciliation.close and quote.issue.

One test for the one acceptance criterion (D45). The posted invoice, the gateway and the real mock ERP adapter are
those of ``test_locked_period``; only the read-back of revenue.recognize is made to fail. Everything is in
``tmp_path``.
"""

from __future__ import annotations

from typing import Any

import pytest
from aios.adapters.erp.mock import read_tools
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.gateway.actions import VerificationResult, report_publish, revenue_recognize
from test_locked_period import LINES, MONTH, _sql, _World, world  # noqa: F401 - world is a fixture

ACTOR = "o2c-accounting"


def _ledger() -> list[tuple[Any, ...]]:
    return _sql("SELECT account_id, debit, credit, reference_id, period FROM gl_entries ORDER BY rowid")


def test_ac1_revenue_and_the_other_o2c_writes_are_really_compensated(
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, case_id = world.gateway, world.cases["o2c"]
    payload = world.payloads["revenue.recognize"]
    invoice_id = payload["invoice_id"]
    monkeypatch.setattr(revenue_recognize, "verify", lambda *_: VerificationResult(False, "injected"))
    action_id = world.simulate("revenue.recognize")["action_id"]
    submitted = gateway.submit_action(actor=ACTOR, run_id="run-1", action_id=action_id, rationale="delivered")
    adapter = LocalTrackerAdapter()
    item = adapter.get(submitted["approval_item_id"])
    adapter.transition(
        item["id"], "approved", item["version"],
        {"decided_by": "human:controller", "decided_at": clock.now().isoformat()},
    )
    result = gateway.execute_action(ACTOR, "run-1", action_id)

    assert result["state"] == "compensated" == gateway.store.get(action_id)["state"]
    rows = _ledger()
    written, mirrored = rows[:3], rows[3:]
    assert mirrored == [(account, credit, debit, ref, period) for account, debit, credit, ref, period in written]
    assert _sql(
        "SELECT account_id, SUM(debit) - SUM(credit) FROM gl_entries WHERE reference_id = ? "
        "AND account_id IN ('1191', '4101') GROUP BY account_id ORDER BY account_id", invoice_id
    ) == [("1191", 0.0), ("4101", 0.0)]

    def run(action_type: str, refs: Any, key: str) -> None:
        operation = gateway.actions[action_type]["compensation"]
        gateway.erp.execute(operation, refs, {}, case_id=case_id, idempotency_key=key)

    def write(operation: str, arguments: dict[str, Any], derived: dict[str, Any], key: str) -> Any:
        return gateway.erp.execute(operation, arguments, derived, case_id=case_id, idempotency_key=key)

    run("revenue.recognize", result["erp_refs"], f"{action_id}:compensation")
    assert _ledger() == rows

    # The reversed invoice counts as not recognised everywhere, and can be recognised again, once.
    def fresh() -> bool:
        results = revenue_recognize.check_invariants(payload, {}, gateway.erp, {})
        return next(r for r in results if r.id == "not_already_recognized").passed

    def totals() -> tuple[Any, Any]:
        derived = report_publish.derive({"period": MONTH, "case_id": case_id}, gateway.erp, {})
        return derived["report_total_twd"], derived["gl_total_twd"]

    def unposted() -> int:
        return read_tools.get_subledger_summary("receivables", MONTH, "E-TW01")["unposted_documents"]

    assert (fresh(), totals(), unposted()) == (True, (0, 0), 1)
    write("post_revenue_journal", payload, {"recognized_twd": 120}, "again")
    assert (fresh(), totals(), unposted()) == (False, (120, 120), 0)
    with pytest.raises(Exception, match="recognised already"):
        write("post_revenue_journal", payload, {"recognized_twd": 120}, "twice")

    # The other three: really run, and the original write is possible again.
    (order_id,) = _sql("SELECT order_id FROM invoices WHERE id = ?", invoice_id)[0]
    for action_type, operation, arguments, derived, table, undone in (
        ("report.publish", "publish_revenue_report", {"period": MONTH}, {"report_total_twd": 120},
         "revenue_reports", "withdrawn"),
        ("reconciliation.close", "close_reconciliation", {"order_id": order_id}, {"open_difference_twd": 0},
         "reconciliations", "reopened"),
        ("quote.issue", "create_quotation",
         {"customer_id": "C-1001", "lines": LINES, "payment_terms": "eom30", "valid_until": "2026-12-31"}, {},
         "quotations", "cancelled"),
    ):
        refs = write(operation, arguments, derived, operation)
        run(action_type, refs, f"{operation}:compensation")
        assert _sql(f"SELECT status FROM {table} WHERE id = ?", refs["document_id"]) == [(undone,)]
        again = write(operation, arguments, derived, f"{operation}:again")
        assert again["document_id"] != refs["document_id"]
