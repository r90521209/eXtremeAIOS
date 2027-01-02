"""XAIOS-340 (D86): supplier_payment.authorize accepts only a review that names this proposal as it is now.

One test per acceptance criterion (D45). The proposals are written by the real mock ERP writer of
``test_locked_period``'s world and read through the gateway's ERP adapter; the reviews are written by the evidence
service's own tool into the real chain. Everything is in ``tmp_path``.
"""

from __future__ import annotations

from typing import Any

from aios.common.config import load_for_service
from aios.evidence import chain
from aios.gateway.actions import supplier_payment_authorize as authorize
from aios.servers import evidence
from test_locked_period import _sql, _World, world  # noqa: F401 - world is a fixture

STEP = "payment_proposal"


def _propose(world: _World, ap_item_id: str) -> str:  # noqa: F811
    """A payment proposal and the execution record the gateway leaves of it; returns its id."""
    case_id = world.cases["p2p"]
    amount, due = _sql("SELECT open_twd, due_date FROM ap_items WHERE id = ?", ap_item_id)[0]
    refs = world.gateway.erp.execute(
        "create_payment_proposal", {"ap_item_id": ap_item_id}, {"proposed_twd": amount, "pay_date": due},
        case_id=case_id, idempotency_key=f"propose-{ap_item_id}",
    )
    _executed(world, refs)
    return str(refs["document_id"])


def _executed(world: _World, refs: Any) -> None:  # noqa: F811
    chain.append(world.cases["p2p"], "execution", {"type": "service", "id": "action-gateway"}, "executed",
                 data={"erp_refs": refs}, step_id=STEP)


def _named(world: _World, proposal_id: str, **changed: str) -> dict[str, Any]:  # noqa: F811
    proposal = world.gateway.erp.get_document(STEP, proposal_id)["document"]
    return {"document_type": STEP, "document_id": proposal_id, "content_hash": proposal["content_hash"], **changed}


def _review(world: _World, verdict: str, *reviewed: dict[str, Any]) -> None:  # noqa: F811
    _, append_review = evidence.make_write_tools(load_for_service().roster)
    answer = append_review(
        actor="assurance-verifier", run_id="run-ctx", case_id=world.cases["p2p"], step_id=STEP, verdict=verdict,
        findings=[], reviewed=list(reviewed) or None,
    )
    assert "record_id" in answer, answer


def _passed(world: _World, proposal_id: str) -> bool:  # noqa: F811
    """What the gateway derives and what its invariant says; they never differ."""
    payload, rules = {"proposal_id": proposal_id}, load_for_service().tenant["business_rules"]
    derived = authorize.derive(payload, world.gateway.erp, rules)
    invariant = next(r for r in authorize.check_invariants(payload, derived, world.gateway.erp, rules)
                     if r.id == "independent_review_passed")
    assert invariant.passed is derived["independent_review_passed"]
    return invariant.passed


def _second_payable(world: _World) -> str:  # noqa: F811
    """The world's AP item of SINV-2 is under an executed proposal; cancelling that frees it for a new one."""
    _sql("UPDATE payment_proposals SET status = 'cancelled' WHERE id = 'PP-2'")
    return "AP-2"


def test_ac1_the_review_must_list_the_proposal_with_its_current_content(world: _World) -> None:  # noqa: F811
    proposal_id = _propose(world, world.post("ap", "post_supplier_invoice")["document_id"])
    _review(world, "pass")
    assert not _passed(world, proposal_id)
    _review(world, "pass", _named(world, proposal_id, content_hash="0" * 64))
    assert not _passed(world, proposal_id)
    _review(world, "pass", _named(world, proposal_id))
    assert _passed(world, proposal_id)

    # The hash is of what is paid: an authorization leaves it, another beneficiary account changes it.
    reviewed = _named(world, proposal_id)
    _sql("UPDATE payment_proposals SET status = 'authorized', authorized_by = 'human:fin.mgr', "
         "authorized_role = 'finance_manager', authorized_at = '2026-12-15' WHERE id = ?", proposal_id)
    assert _named(world, proposal_id) == reviewed
    for column, value in (("bank_account", "another"), ("amount_twd", 1)):
        (before,) = _sql(f"SELECT {column} FROM payment_proposals WHERE id = ?", proposal_id)[0]
        _sql(f"UPDATE payment_proposals SET {column} = ? WHERE id = ?", value, proposal_id)
        assert _named(world, proposal_id) != reviewed
        assert not _passed(world, proposal_id)
        _sql(f"UPDATE payment_proposals SET {column} = ? WHERE id = ?", before, proposal_id)
    assert _passed(world, proposal_id)
    _executed(world, {"document_type": STEP, "document_id": proposal_id})  # the review must follow the last execution
    assert not _passed(world, proposal_id)


def test_ac2_the_review_of_another_proposal_says_nothing_about_this_one(world: _World) -> None:  # noqa: F811
    payable = world.post("ap", "post_supplier_invoice")["document_id"]
    _executed(world, {"document_type": "ap_item", "document_id": payable})
    first = _propose(world, payable)
    second = _propose(world, _second_payable(world))
    _review(world, "fail", _named(world, first))
    _review(world, "pass", _named(world, second))
    assert (_passed(world, first), _passed(world, second)) == (False, True)
    _review(world, "pass", _named(world, first))  # the second keeps its own review although this one is newer
    assert (_passed(world, first), _passed(world, second)) == (True, True)
    # Without a clear subject (no proposal, an id that never existed, or the executed AP item's) a fail stands against both.
    for unclear in ([], [_named(world, first, document_id="PP-TYPO")], [_named(world, first, document_id=payable)]):
        _review(world, "fail", *unclear)
        assert (_passed(world, first), _passed(world, second)) == (False, False)
        _review(world, "pass", _named(world, first))
        _review(world, "pass", _named(world, second))
        assert (_passed(world, first), _passed(world, second)) == (True, True)
