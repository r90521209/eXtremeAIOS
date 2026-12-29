"""Action ``supplier_payment.execute``: send the authorized payment, once (XAIOS-185). CONTROL CHAIN.

The payload names only the proposal. ``amount_twd`` is the authorized amount, ``bank_account`` the vendor master's
now; ``bank_account_changed_since_authorization`` compares it, and its change date, with what was authorized (the
proposal's, which the authorization required to be unchanged). ``exceeds_dual_approval_threshold`` follows the tenant
rule and is ``None`` when it cannot be decided, which the approval point counts as met. There is no compensation.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions.supplier_payment_propose import ap_item, block_state

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"proposal_id": _TEXT},
    "required": ["proposal_id"],
    "additionalProperties": False,
}


def _proposal(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("payment_proposal", payload["proposal_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {
        "amount_twd": None, "bank_account": None, "bank_account_changed_since_authorization": None,
        "exceeds_dual_approval_threshold": None, "supplier_payment_block": None,
    }
    proposal = _proposal(payload, erp)
    if proposal is None:
        return derived
    try:
        amount = money(number(proposal["amount_twd"]))
        derived["amount_twd"] = amount
        derived["exceeds_dual_approval_threshold"] = amount > number(rules["supplier_payment"]["dual_approval_threshold_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    derived["supplier_payment_block"] = block_state(proposal["ap_item_id"], proposal["supplier_id"], erp)
    supplier = read(erp.get_supplier(proposal["supplier_id"]), "supplier")
    if supplier is not None and supplier.get("bank_account"):
        derived["bank_account"] = supplier["bank_account"]
        derived["bank_account_changed_since_authorization"] = (
            supplier["bank_account"] != proposal["bank_account"]
            or supplier.get("bank_account_changed_at") != proposal["bank_account_changed_at"]
        )
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    proposal = _proposal(payload, erp)
    payments = read(erp.search_documents("bank_payment", {"proposal_id": payload["proposal_id"]}), "documents")
    authorized = (
        proposal is not None and proposal["status"] == "authorized"
        and str(proposal["authorized_by"]).startswith("human:") and not payments
    )
    amount = derived.get("amount_twd")
    equals = proposal is not None and amount is not None and number(amount) == money(number(proposal["amount_twd"]))
    beneficiary = (
        proposal is not None and derived.get("bank_account") == proposal["bank_account"]
        and derived.get("bank_account_changed_since_authorization") is False
    )
    item = None if proposal is None else ap_item(proposal["ap_item_id"], erp)
    still_open = item is not None and amount is not None and money(number(item["open_twd"])) == number(amount)
    unblocked = derived.get("supplier_payment_block") is False
    return [
        InvariantResult(
            "no_payment_block", unblocked,
            "" if unblocked else "the supplier or the invoice has a payment block, or it cannot be read",
        ),
        InvariantResult(
            "proposal_authorized", authorized,
            "" if authorized else "the proposal is not authorized by a human, or has been executed already",
        ),
        InvariantResult(
            "amount_equals_authorized", equals, "" if equals else "the authorized amount cannot be determined"
        ),
        InvariantResult(
            "beneficiary_equals_authorized", beneficiary,
            "" if beneficiary else "the vendor master bank account differs from the authorized account",
        ),
        InvariantResult(
            "ap_still_open", still_open, "" if still_open else "the AP item is not open for the authorized amount"
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    payment = read(erp.get_document("bank_payment", erp_refs.get("document_id")), "document")
    if payment is None or payment["proposal_id"] != payload["proposal_id"] or payment["status"] != "sent":
        return VerificationResult(False, "the bank payment is not in the ERP with status sent")
    try:
        same = money(number(payment["amount_twd"])) == number(derived["amount_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        same = False
    if not same or payment["bank_account"] != derived.get("bank_account"):
        return VerificationResult(False, "the payment differs from the authorized amount or account")
    return VerificationResult(True)
