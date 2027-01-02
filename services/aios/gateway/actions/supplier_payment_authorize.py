"""Action ``supplier_payment.authorize``: a person authorizes one proposed payment (XAIOS-185). CONTROL CHAIN.

The approval point is ``required`` for every amount (autonomy_cap 2). The agent only asks; the ERP records the human
who approved (:func:`approval_facts`, taken from the gateway's own action record, never from the payload).

``independent_review_passed`` needs a real review of this very proposal (D86): among the ``independent_review``
records of step ``payment_proposal`` on the case's chain, leaving out those that name only other proposals, the newest
has verdict ``pass``, was written after the last execution on this proposal, and lists its id with the content hash the
ERP returns now (only the assurance verifier can write one, through the evidence service). ``bank_account`` is the vendor
master's now; ``bank_account_changed_since_proposal`` compares it, and its change date, with what the proposal stored.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

from aios.evidence import chain
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions.supplier_payment_propose import block_state

__all__ = ["PAYLOAD_SCHEMA", "approval_facts", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"proposal_id": _TEXT},
    "required": ["proposal_id"],
    "additionalProperties": False,
}
_REVIEWED_STEP = _REVIEWED_DOCUMENT = "payment_proposal"


def _proposal(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("payment_proposal", payload["proposal_id"]), "document")


def _listed_proposals(review: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The payment proposals a review says it checked (``append_review`` parameter ``reviewed``)."""
    listed = review.get("reviewed")
    return [
        entry for entry in (listed if isinstance(listed, list) else [])
        if isinstance(entry, Mapping) and entry.get("document_type") == _REVIEWED_DOCUMENT
    ]


def _review_problem(proposal: Mapping[str, Any]) -> str:
    """Why this proposal, as the ERP holds it now, has no passing independent review (``""`` when it has one).

    Only the newest review of the step that is not about other proposals counts. A review that names no proposal, or an
    id that is no payment proposal an execution of the case wrote (a slip, or the id of its AP item or invoice), is not
    skipped, so a fail without a clear subject still stops the payment.
    """
    executed: dict[Any, int] = {}  # payment proposal id -> position of its last execution
    reviews: list[tuple[int, Mapping[str, Any]]] = []
    for index, record in enumerate(chain.read(proposal["case_id"], kinds=["execution", "independent_review"])):
        if record["kind"] == "execution":
            refs = chain.full_data(record).get("erp_refs") or {}
            if refs.get("document_type") == _REVIEWED_DOCUMENT:
                executed[refs.get("document_id")] = index
        elif record.get("step_id") == _REVIEWED_STEP:
            reviews.append((index, chain.full_data(record)))  # a long review is stored as a blob
    created = executed.pop(proposal["id"], None)
    newest: tuple[int, Mapping[str, Any]] | None = None
    for index, review in reviews:
        named = [entry.get("document_id") for entry in _listed_proposals(review)]
        if not named or not all(isinstance(name, str) and name in executed for name in named):
            newest = (index, review)
    if created is None or newest is None or newest[0] <= created:
        return "no independent review of this payment proposal follows its last execution"
    if newest[1].get("verdict") != "pass":
        return "the latest independent review of this payment proposal did not pass"
    content_hash = proposal.get("content_hash")
    if not content_hash or not any(
        entry.get("document_id") == proposal["id"] and entry.get("content_hash") == content_hash
        for entry in _listed_proposals(newest[1])
    ):
        return "the latest independent review does not list this payment proposal with its current content hash"
    return ""


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {
        "proposed_twd": None, "bank_account": None, "bank_account_changed_since_proposal": None,
        "independent_review_passed": False, "supplier_payment_block": None,
    }
    proposal = _proposal(payload, erp)
    if proposal is None:
        return derived
    try:
        derived["proposed_twd"] = money(number(proposal["amount_twd"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    supplier = read(erp.get_supplier(proposal["supplier_id"]), "supplier")
    if supplier is not None and supplier.get("bank_account"):
        derived["bank_account"] = supplier["bank_account"]
        derived["bank_account_changed_since_proposal"] = (
            supplier["bank_account"] != proposal["bank_account"]
            or supplier.get("bank_account_changed_at") != proposal["bank_account_changed_at"]
        )
    derived["supplier_payment_block"] = block_state(proposal["ap_item_id"], proposal["supplier_id"], erp)
    derived["independent_review_passed"] = not _review_problem(proposal)
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    proposal = _proposal(payload, erp)
    is_open = proposal is not None and proposal["status"] == "proposed" and derived.get("proposed_twd") is not None
    unreviewed = "the payment proposal does not exist" if proposal is None else _review_problem(proposal)
    reviewed = derived.get("independent_review_passed") is True and not unreviewed
    unchanged = derived.get("bank_account_changed_since_proposal") is False
    unblocked = derived.get("supplier_payment_block") is False
    return [
        InvariantResult("proposal_open", is_open, "" if is_open else "the payment proposal is not in status proposed"),
        InvariantResult(
            "no_payment_block", unblocked,
            "" if unblocked else "the supplier or the invoice has a payment block, or it cannot be read",
        ),
        InvariantResult("independent_review_passed", reviewed, unreviewed),
        InvariantResult(
            "bank_account_unchanged", unchanged,
            "" if unchanged else "the vendor master bank account changed since the proposal, or cannot be read",
        ),
    ]


def approval_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """Who approved, for the ERP write; an approval that is not a person's decision gives none (the write refuses)."""
    approval = record.get("approval") or {}
    if approval.get("decision") != "approved":
        return {"authorized_by": None, "authorized_role": None}
    return {"authorized_by": approval.get("decided_by"), "authorized_role": record["gate"]["approver_role"]}


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    proposal = _proposal(payload, erp)
    if proposal is None or proposal["status"] != "authorized":
        return VerificationResult(False, "the payment proposal is not authorized in the ERP")
    if not str(proposal["authorized_by"]).startswith("human:") or not proposal["authorized_role"]:
        return VerificationResult(False, "the approving human is not recorded on the proposal")
    return VerificationResult(True)
