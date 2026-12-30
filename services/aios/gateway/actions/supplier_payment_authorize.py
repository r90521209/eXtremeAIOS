"""Action ``supplier_payment.authorize``: a person authorizes one proposed payment (XAIOS-185). CONTROL CHAIN.

The approval point is ``required`` for every amount (autonomy_cap 2). The agent only asks; the ERP records the human
who approved (:func:`approval_facts`, taken from the gateway's own action record, never from the payload).

``independent_review_passed`` needs a real review: the newest ``independent_review`` record of step
``payment_proposal`` on the case's chain has verdict ``pass`` and was written after the execution that created this
proposal (only the assurance verifier can write one, through the evidence service). ``bank_account`` is the vendor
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
_REVIEWED_STEP = "payment_proposal"


def _proposal(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("payment_proposal", payload["proposal_id"]), "document")


def _reviewed(proposal: Mapping[str, Any]) -> bool:
    """The newest review of the proposal step is a pass and is later than the creation of this proposal."""
    records = chain.read(proposal["case_id"], kinds=["execution", "independent_review"])
    created = None
    review: tuple[int, Mapping[str, Any]] | None = None
    for index, record in enumerate(records):
        if record["kind"] == "execution":
            if (chain.full_data(record).get("erp_refs") or {}).get("document_id") == proposal["id"]:
                created = index
        elif record.get("step_id") == _REVIEWED_STEP:
            review = (index, record)
    if created is None or review is None or review[0] <= created:
        return False
    return chain.full_data(review[1]).get("verdict") == "pass"  # a long review is stored as a blob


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
    derived["independent_review_passed"] = _reviewed(proposal)
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    proposal = _proposal(payload, erp)
    is_open = proposal is not None and proposal["status"] == "proposed" and derived.get("proposed_twd") is not None
    reviewed = derived.get("independent_review_passed") is True
    unchanged = derived.get("bank_account_changed_since_proposal") is False
    unblocked = derived.get("supplier_payment_block") is False
    return [
        InvariantResult("proposal_open", is_open, "" if is_open else "the payment proposal is not in status proposed"),
        InvariantResult(
            "no_payment_block", unblocked,
            "" if unblocked else "the supplier or the invoice has a payment block, or it cannot be read",
        ),
        InvariantResult(
            "independent_review_passed", reviewed,
            "" if reviewed else "no independent review with verdict pass exists for the payment proposal step",
        ),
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
