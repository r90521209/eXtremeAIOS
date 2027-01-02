"""Action ``payment.apply``: apply a bank receipt to one invoice (full, exactly matching payments are the tested case).

``difference_twd`` (invoice open amount minus receipt amount) and ``match_confidence`` are computed by the
gateway from the ERP, never taken from the agent. The confidence is 1.0 only when payer, amount and
reference all match exactly: the receipt's payer is the invoice's customer id, the receipt amount equals the
invoice open amount, the applied amount_twd equals the receipt amount (no partial application), and the receipt reference is the invoice number (exact string comparison, no fuzzy
match). Anything else is 0.0, which the approval policy routes to the finance manager.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, period_open, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "receipt_id": _TEXT,
        "invoice_id": _TEXT,
        "amount_twd": {"type": "number", "exclusiveMinimum": 0},
    },
    "required": ["receipt_id", "invoice_id", "amount_twd"],
    "additionalProperties": False,
}


def _receipt(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    for receipt in read(erp.get_bank_receipts(), "receipts"):
        if receipt["id"] == payload["receipt_id"]:
            return receipt  # type: ignore[no-any-return]
    return None


def _item(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    items = read(erp.get_ar_items(invoice_id=payload["invoice_id"]), "items")
    return items[0] if items else None  # type: ignore[no-any-return]


def _invoice_no(payload: Mapping[str, Any], erp: Any) -> Any:
    invoice = read(erp.get_document("invoice", payload["invoice_id"]), "document")
    return None if invoice is None else invoice.get("invoice_no")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``difference_twd`` and ``match_confidence``; both ``None`` when the receipt or the invoice cannot be read."""
    derived: dict[str, Any] = {"match_confidence": None, "difference_twd": None}
    receipt, item = _receipt(payload, erp), _item(payload, erp)
    if receipt is None or item is None:
        return derived
    try:
        difference = number(item["open_twd"]) - number(receipt["amount_twd"])
        full = number(payload["amount_twd"]) == number(receipt["amount_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return derived
    exact = (
        receipt.get("payer") == item.get("customer_id")
        and difference == 0
        and full
        and receipt.get("reference") == _invoice_no(payload, erp)
    )
    return {"match_confidence": Decimal("1.0") if exact else Decimal("0.0"), "difference_twd": money(difference)}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    receipt, item = _receipt(payload, erp), _item(payload, erp)
    try:
        amount = number(payload["amount_twd"])
        unapplied = None if receipt is None else number(receipt["unapplied_twd"])
        open_twd = None if item is None else number(item["open_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        amount, unapplied, open_twd = Decimal(0), None, None
    if unapplied is None:
        unapplied_result = InvariantResult("receipt_unapplied", False, "the bank receipt does not exist")
    elif unapplied < amount:
        unapplied_result = InvariantResult(
            "receipt_unapplied", False, f"the bank receipt has {unapplied} unapplied, less than {amount}"
        )
    else:
        unapplied_result = InvariantResult("receipt_unapplied", True)
    same = receipt is not None and item is not None and receipt.get("payer") == item.get("customer_id")
    if open_twd is None:
        over = InvariantResult("not_over_apply", False, "the invoice open amount cannot be determined")
    elif amount > open_twd:
        over = InvariantResult("not_over_apply", False, f"amount_twd {amount} exceeds the invoice open amount {open_twd}")
    else:
        over = InvariantResult("not_over_apply", True)
    open_ok, open_detail = period_open(erp)  # the payment journal is dated by the ERP clock (XAIOS-337)
    return [
        InvariantResult("period_open", open_ok, open_detail),
        unapplied_result,
        InvariantResult("same_customer", same, "" if same else "the receipt payer is not the customer of the invoice"),
        over,
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    """The invoice open amount is now (open before - amount_twd); open before = difference + receipt amount.

    The ledger holds a balanced journal of this receipt debiting 1101 and crediting 1191 with amount_twd. The refs of the write name
    the invoice only, so one receipt applied twice is covered by also requiring the net 1191 credit of all its
    journals to equal what has been applied of the receipt.
    """
    item, receipt = _item(payload, erp), _receipt(payload, erp)
    if item is None or receipt is None or derived.get("difference_twd") is None:
        return VerificationResult(False, "the AR item or the bank receipt cannot be read back from the ERP")
    try:
        before = number(derived["difference_twd"]) + number(receipt["amount_twd"])
        expected = before - number(payload["amount_twd"])
        actual = number(item["open_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the invoice open amount cannot be read back")
    if money(actual) != money(expected):
        return VerificationResult(False, f"the invoice open amount is {actual}, expected {expected}")
    journals: dict[Any, list[Mapping[str, Any]]] = {}
    for entry in read(erp.get_gl_entries(reference_id=payload["receipt_id"]), "entries") or []:
        journals.setdefault(entry.get("entry_no"), []).append(entry)
    try:
        amount = money(number(payload["amount_twd"]))
        posted, total = False, Decimal(0)
        for lines in journals.values():
            debit = sum((number(e["debit"]) for e in lines), Decimal(0))
            credit = sum((number(e["credit"]) for e in lines), Decimal(0))
            receivable = sum(
                (number(e["credit"]) - number(e["debit"]) for e in lines if e["account_id"] == "1191"), Decimal(0)
            )
            bank = sum((number(e["debit"]) for e in lines if e["account_id"] == "1101"), Decimal(0))
            posted = posted or (money(debit) == money(credit) and money(receivable) == amount and money(bank) == amount)
            total += receivable
        applied = number(receipt["amount_twd"]) - number(receipt["unapplied_twd"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the payment journal amounts cannot be compared")
    if not posted or money(total) != money(applied):
        return VerificationResult(False, "the payment journal cannot be read back from the ERP")
    return VerificationResult(True)
