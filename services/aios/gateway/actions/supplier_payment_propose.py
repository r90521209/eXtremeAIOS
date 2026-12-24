"""Action ``supplier_payment.propose``: propose the payment of one open AP item (XAIOS-185).

The payload names only the AP item. Every figure is the gateway's: ``proposed_twd`` is the open amount, ``pay_date``
is the due date of the AP item, ``bank_account`` is read from the vendor master (never from a payload, a case fact or
an invoice). ``early_payment`` is true while the ERP date is before the due date: the payment would leave before it is
due, which the invariant refuses unless the tenant allows early payment. ``bank_account_changed_days_ago`` is
:data:`NEVER_CHANGED` for an account that was never changed. A value that cannot be read is ``None``: the approval
point then counts it as met (a person decides) and the invariant that needs it fails.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["NEVER_CHANGED", "PAYLOAD_SCHEMA", "ap_item", "check_invariants", "derive", "verify"]

NEVER_CHANGED = 99999
_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ap_item_id": _TEXT},
    "required": ["ap_item_id"],
    "additionalProperties": False,
}


def ap_item(item_id: Any, erp: Any) -> Mapping[str, Any] | None:
    """The AP item with this id, or ``None`` (the ERP has no read by id, so the list is filtered)."""
    return next((item for item in read(erp.get_ap_items(), "items") or [] if item["id"] == item_id), None)


def _documents(payload: Mapping[str, Any], erp: Any) -> tuple[Any, Any, Any]:
    item = ap_item(payload["ap_item_id"], erp)
    if item is None:
        return None, None, None
    invoice = read(erp.get_document("supplier_invoice", item["invoice_id"]), "document")
    supplier = read(erp.get_supplier(item["supplier_id"]), "supplier")
    return item, invoice, supplier


def block_state(ap_item_id: Any, supplier_id: Any, erp: Any) -> bool | None:
    """Whether a payment block stands on the supplier master or the AP item's invoice, re-read from the ERP now.

    ``False`` only when both are explicitly unblocked; ``None`` (fail closed) when anything cannot be read.
    """
    item = ap_item(ap_item_id, erp)
    if item is None:
        return None
    invoice = read(erp.get_document("supplier_invoice", item["invoice_id"]), "document")
    supplier = read(erp.get_supplier(supplier_id), "supplier")
    if invoice is None or supplier is None or "payment_block" not in invoice:
        return None
    supplier_block = supplier.get("payment_block")
    if not isinstance(supplier_block, bool):
        return None
    return supplier_block or invoice["payment_block"] is not None


def _changed_days_ago(supplier: Mapping[str, Any], today: date) -> int | None:
    changed = supplier.get("bank_account_changed_at")
    if changed is None:
        return NEVER_CHANGED
    try:
        return (today - date.fromisoformat(str(changed)[:10])).days
    except ValueError:
        return None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {
        "proposed_twd": None, "pay_date": None, "bank_account": None, "bank_account_changed_days_ago": None,
        "supplier_payment_block": None, "early_payment": None,
    }
    item, _, supplier = _documents(payload, erp)
    if item is None:
        return derived
    try:
        derived["proposed_twd"] = money(number(item["open_twd"]))
        due = date.fromisoformat(item["due_date"])
        derived["pay_date"] = due.isoformat()
        derived["early_payment"] = erp.today() < due
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    if supplier is not None:
        derived["bank_account"] = supplier.get("bank_account") or None
        if derived["bank_account"] is not None:
            derived["bank_account_changed_days_ago"] = _changed_days_ago(supplier, erp.today())
        block = supplier.get("payment_block")
        derived["supplier_payment_block"] = block if isinstance(block, bool) else None
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    item, invoice, _ = _documents(payload, erp)
    proposals = read(erp.search_documents("payment_proposal", {"ap_item_id": payload["ap_item_id"]}, 100), "documents")
    in_proposal = any(p["status"] != "cancelled" for p in proposals or [])
    amount = derived.get("proposed_twd")
    is_open = (
        item is not None and invoice is not None and invoice["status"] == "posted" and not in_proposal
        and number(item["open_twd"]) > 0
    )
    equals = item is not None and amount is not None and number(amount) == money(number(item["open_twd"]))
    from_master = derived.get("bank_account") is not None
    unblocked = (
        derived.get("supplier_payment_block") is False and invoice is not None and invoice["payment_block"] is None
    )
    early = derived.get("early_payment")
    allowed_early = rules.get("supplier_payment", {}).get("early_payment_allowed") is True
    not_early = derived.get("pay_date") is not None and (early is False or (early is True and allowed_early))
    return [
        InvariantResult(
            "ap_item_open", is_open,
            "" if is_open else "the AP item does not exist, is not open and posted, or is in a payment proposal already",
        ),
        InvariantResult(
            "amount_equals_open", equals, "" if equals else "the open amount of the AP item cannot be determined"
        ),
        InvariantResult(
            "bank_account_from_master", from_master,
            "" if from_master else "the vendor master has no bank account for the supplier",
        ),
        InvariantResult(
            "no_payment_block", unblocked, "" if unblocked else "the supplier or the invoice has a payment block"
        ),
        InvariantResult(
            "not_before_due", not_early,
            "" if not_early else "the AP item is not due yet and the tenant does not allow early payment; wait for the due date",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    proposal = read(erp.get_document("payment_proposal", erp_refs.get("document_id")), "document")
    if proposal is None or proposal["ap_item_id"] != payload["ap_item_id"] or proposal["status"] != "proposed":
        return VerificationResult(False, "the payment proposal is not in the ERP with status proposed")
    try:
        same = number(proposal["amount_twd"]) == Decimal(str(derived["proposed_twd"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        same = False
    if not same or proposal["bank_account"] != derived.get("bank_account"):
        return VerificationResult(False, "the proposal amount or beneficiary account differs from the derived one")
    return VerificationResult(True)
