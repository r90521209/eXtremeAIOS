"""XAIOS-233: the compensations of the P2P writes from requisition to payables.

One test for the one acceptance criterion (D45). The matched invoice, the gateway and the real mock ERP adapter are
those of ``test_locked_period``; only the read-back of ap.post is made to fail. Everything is in ``tmp_path``.
"""

from __future__ import annotations

import pytest
from aios.adapters.erp.mock.write_framework import IntegrityRejected
from aios.gateway.actions import VerificationResult, ap_post
from test_locked_period import _dump, _sql, _World, world  # noqa: F401 - world is a fixture

ACTOR = "p2p-payables"
# Each compensation and the argument its own writer function takes the document id as.
COMPENSATIONS = {
    "cancel_purchase_requisition": "requisition_id",
    "release_budget_commitment": "commitment_id",
    "cancel_sourcing_event": "sourcing_event_id",
    "cancel_rfq": "rfq_id",
    "revoke_award": "rfq_id",
    "cancel_purchase_order": "po_id",
    "reverse_goods_receipt": "receipt_id",
    "reverse_inspection_result": "inspection_report_id",
    "cancel_supplier_invoice": "invoice_id",
    "reblock_invoice_match": "invoice_id",
    "reverse_supplier_invoice": "ap_item_id",
}
STATE = (
    "SELECT s.status, b.status, c.committed_twd, c.spent_twd, (SELECT COUNT(*) FROM ap_items WHERE invoice_id = s.id) "
    "FROM supplier_invoices s, budget_commitments b, cost_centers c "
    "WHERE s.id = 'SINV-1' AND b.id = 'BC-1' AND c.id = b.cost_center"
)


def test_ac1_a_payables_posting_whose_read_back_fails_is_compensated(
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, case_id = world.gateway, world.cases["p2p"]
    monkeypatch.setattr(ap_post, "verify", lambda *_: VerificationResult(False, "injected"))
    ((status, commitment, committed, spent, items),) = _sql(STATE)
    assert (status, commitment, items) == ("matched", "committed", 0)

    action_id = world.simulate("ap.post")["action_id"]
    submitted = gateway.submit_action(actor=ACTOR, run_id="run-1", action_id=action_id, rationale="as matched")
    assert submitted["state"] == "approved", submitted  # the tenant's policy lets this amount through
    result = gateway.execute_action(ACTOR, "run-1", action_id)

    assert result["state"] == "compensated" == gateway.store.get(action_id)["state"], result
    assert _sql(STATE) == [("matched", "committed", committed, spent, 0)]
    # The posting and its mirror: both stay in the ledger and every account of them nets to 0.
    assert _sql("SELECT COUNT(*) FROM gl_entries WHERE reference_id = 'SINV-1'") == [(6,)]
    assert _sql(
        "SELECT account_id, ROUND(SUM(debit) - SUM(credit), 2) FROM gl_entries WHERE reference_id = 'SINV-1' "
        "GROUP BY account_id ORDER BY account_id"
    ) == [("1268", 0.0), ("2171", 0.0), ("2179", 0.0)]

    before = _dump()
    refs = result["erp_refs"]
    again = gateway.erp.execute(
        "reverse_supplier_invoice", refs, {}, case_id=case_id, idempotency_key=f"{action_id}:compensation"
    )
    assert again == refs and _dump() == before

    # All 11 reach their own function: each one, asked for a document that does not exist, answers about its table.
    # Two pairs share a table, so the function that was called and the id it got are recorded too.
    writer, called = gateway.erp._writer, []

    def record(name: str) -> None:
        real = getattr(writer, name)

        def spy(key: str, **arguments: object) -> object:
            called.append((name, arguments))
            return real(key, **arguments)

        monkeypatch.setattr(writer, name, spy)

    for name in COMPENSATIONS:
        record(name)
    for operation, argument in COMPENSATIONS.items():
        called.clear()
        with pytest.raises(IntegrityRejected, match="'NONE' does not exist in "):
            gateway.erp.execute(operation, {"document_id": "NONE"}, {}, case_id=case_id, idempotency_key=operation)
        assert called == [(operation, {"case_id": case_id, argument: "NONE"})]
    assert _dump() == before
