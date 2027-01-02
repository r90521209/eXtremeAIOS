"""XAIOS-233 and XAIOS-246: the compensations of the P2P writes, from requisition to payables and of the payment.

One test per story, each for its one acceptance criterion (D45). The matched invoice, the gateway and the real mock ERP
adapter are those of ``test_locked_period``; only the read-back of ap.post (XAIOS-233) or of
supplier_payment.authorize (XAIOS-246) is made to fail. Everything is in ``tmp_path``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from aios.adapters.erp.mock.write_framework import IntegrityRejected
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.evidence import chain
from aios.gateway.actions import VerificationResult, ap_post, supplier_payment_authorize
from aios.tools import approve
from test_locked_period import NOW, _dump, _sql, _World, world  # noqa: F401 - world is a fixture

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


# --- XAIOS-246 -------------------------------------------------------------------------------------

PAYMENT_COMPENSATIONS = {
    "cancel_payment_proposal": "proposal_id",
    "revoke_payment_authorization": "proposal_id",
    "reopen_payment_reconciliation": "reconciliation_id",
}
AUTHORIZATION = "SELECT status, authorized_by, authorized_role, authorized_at FROM payment_proposals WHERE id = ?"


def _simulate(world: _World, action: str, step_id: str, role: str, actor: str, payload: dict[str, str]) -> Any:  # noqa: F811
    """Claim a new step of the P2P case and simulate ``action`` in it."""
    case_id = world.cases["p2p"]
    lease = {"holder": actor, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step = LocalTrackerAdapter().create(
        "step",
        {"case_id": case_id, "process_id": "p2p", "step_id": step_id, "role": role, "status": "in_progress",
         "lease": lease},
        f"step-{step_id}",
    ).item["id"]
    return world.gateway.simulate_action(
        actor=actor, run_id="run-1", case_id=case_id, step_item_id=step, action_type=action, payload=payload
    )


def _reviewed(gateway: Any, proposal_id: str) -> dict[str, str]:
    """The proposal as the verifier names it in its review (D86)."""
    proposal = gateway.erp.get_document("payment_proposal", proposal_id)["document"]
    return {"document_type": "payment_proposal", "document_id": proposal_id, "content_hash": proposal["content_hash"]}


def test_ac1_a_payment_authorization_whose_read_back_fails_is_revoked(
    world: _World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, case_id = world.gateway, world.cases["p2p"]
    ap_item_id = world.post("ap", "post_supplier_invoice")["document_id"]
    _sql("UPDATE clock SET sim_time = '2027-01-10T00:00:00.000000Z' WHERE id = 1")  # the payable is due

    def run(actor: str, action_id: str) -> Any:
        gateway.submit_action(actor=actor, run_id="run-1", action_id=action_id, rationale="as matched")
        return gateway.execute_action(actor, "run-1", action_id)

    proposing = _simulate(world, "supplier_payment.propose", "payment_proposal", "payables", ACTOR,
                          {"ap_item_id": ap_item_id})
    proposed = run(ACTOR, proposing["action_id"])
    assert proposed["state"] == "verified", proposed
    proposal_id = proposed["erp_refs"]["document_id"]
    chain.append(case_id, "independent_review", {"type": "agent", "id": "assurance-verifier"}, "reviewed",
                 data={"verdict": "pass", "findings": [], "reviewed": [_reviewed(gateway, proposal_id)]},
                 step_id="payment_proposal")

    written: list[tuple[Any, ...]] = []

    def fail(*_: object) -> VerificationResult:
        written.extend(_sql(AUTHORIZATION, proposal_id))
        return VerificationResult(False, "injected")

    monkeypatch.setattr(supplier_payment_authorize, "verify", fail)
    treasury = "p2p-treasury"
    action_id = _simulate(world, "supplier_payment.authorize", "payment_approval", "treasury", treasury,
                          {"proposal_id": proposal_id})["action_id"]
    submitted = gateway.submit_action(actor=treasury, run_id="run-1", action_id=action_id, rationale="reviewed")
    assert submitted["state"] == "pending_approval", submitted
    assert approve.main([submitted["approval_item_id"], "--as", "human:fin.mgr", "--decision", "approved"]) == 0
    result = gateway.execute_action(treasury, "run-1", action_id)

    assert result["state"] == "compensated" == gateway.store.get(action_id)["state"], result
    assert [row[:3] for row in written] == [("authorized", "human:fin.mgr", "finance_manager")]
    assert _sql(AUTHORIZATION, proposal_id) == [("proposed", None, None, None)]
    before = _dump()
    refs = result["erp_refs"]
    again = gateway.erp.execute(
        "revoke_payment_authorization", refs, {}, case_id=case_id, idempotency_key=f"{action_id}:compensation"
    )
    assert again == refs and _dump() == before

    # All three reach their own function, with the document id under that function's own argument name.
    writer, called = gateway.erp._writer, []

    def record(name: str) -> None:
        real = getattr(writer, name)

        def spy(key: str, **arguments: object) -> object:
            called.append((name, arguments))
            return real(key, **arguments)

        monkeypatch.setattr(writer, name, spy)

    for name in PAYMENT_COMPENSATIONS:
        record(name)
    for operation, argument in PAYMENT_COMPENSATIONS.items():
        called.clear()
        with pytest.raises(IntegrityRejected, match="'NONE' does not exist in "):
            gateway.erp.execute(operation, {"document_id": "NONE"}, {}, case_id=case_id, idempotency_key=operation)
        assert called == [(operation, {"case_id": case_id, argument: "NONE"})]
    assert _dump() == before
