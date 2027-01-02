"""Action ``revenue.recognize``: recognise the revenue of one invoice (journal: debit 1191 with the total including
VAT, credit 4101 with the amount excluding VAT, credit 2204 with the VAT; D81).

The payload names only the invoice and the accounting period. The amount (``recognized_twd``, the invoice
amount excluding VAT) and ``trigger_met`` are derived by the gateway from the ERP, never taken from the agent.
The tenant's ``revenue.recognition_trigger`` decides what must hold: ``delivery_confirmed`` needs a delivered
shipment, ``shipment_released`` a released one; either way the invoice must be issued. The period is the
month of the invoice date (``issued_at``); the payload period must equal it and take postings (XAIOS-337).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import (
    money,
    number,
    period_open,
    posting_stands,
    read,
)

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "invoice_id": {"type": "string", "minLength": 1},
        "period": {"type": "string", "pattern": r"^\d{4}-\d{2}$"},
    },
    "required": ["invoice_id", "period"],
    "additionalProperties": False,
}

_TRIGGER_STATUSES = {"delivery_confirmed": ("delivered",), "shipment_released": ("released", "delivered")}


def _invoice(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("invoice", payload["invoice_id"]), "document")  # type: ignore[no-any-return]


def _shipment(invoice: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("shipment", invoice.get("shipment_id")), "document")  # type: ignore[no-any-return]


def _period(invoice: Mapping[str, Any]) -> str | None:
    issued = invoice.get("issued_at")
    return issued[:7] if isinstance(issued, str) and len(issued) >= 7 else None


def _trigger_met(invoice: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    statuses = _TRIGGER_STATUSES.get(rules.get("revenue", {}).get("recognition_trigger"))
    shipment = _shipment(invoice, erp)
    return (
        statuses is not None
        and shipment is not None
        and shipment.get("order_id") == invoice.get("order_id")
        and shipment.get("status") in statuses
        and invoice.get("status") == "issued"
    )


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``recognized_twd`` is ``None`` when the invoice amount cannot be read; ``trigger_met`` is a boolean."""
    derived: dict[str, Any] = {"recognized_twd": None, "trigger_met": False}
    invoice = _invoice(payload, erp)
    if invoice is None:
        return derived
    try:
        derived["recognized_twd"] = money(number(invoice["subtotal_twd"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    derived["trigger_met"] = _trigger_met(invoice, erp, rules)
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    invoice = _invoice(payload, erp)
    if invoice is None:
        gone = "the invoice does not exist"
        return [
            InvariantResult(name, False, gone)
            for name in ("trigger_met", "not_already_recognized", "amount_ex_vat", "period_open")
        ]
    met = bool(derived.get("trigger_met"))
    trigger = InvariantResult("trigger_met", met, None if met else "the tenant's recognition trigger has not occurred")
    entries = read(erp.get_gl_entries(reference_id=payload["invoice_id"]), "entries")
    stands = posting_stands(entries)
    fresh = InvariantResult(
        "not_already_recognized", not stands, "a revenue journal exists for the invoice already" if stands else None
    )
    try:
        total, tax = money(number(invoice["total_twd"])), money(number(invoice["tax_twd"]))
        amount_ok = derived.get("recognized_twd") is not None and money(number(derived["recognized_twd"])) == total - tax
    except (InvalidOperation, KeyError, TypeError, ValueError):
        amount_ok = False
    amount = InvariantResult(
        "amount_ex_vat", amount_ok, None if amount_ok else "the amount is not the invoice amount excluding VAT"
    )
    # The payload period must be the month of the invoice date, and that period must take postings (XAIOS-337).
    if _period(invoice) == payload["period"]:
        period_ok, period_detail = period_open(erp, payload["period"])
    else:
        period_ok, period_detail = False, "the period is not the month of the invoice date"
    period = InvariantResult("period_open", period_ok, None if period_ok else period_detail)
    return [trigger, fresh, amount, period]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    entries = read(erp.get_gl_entries(reference_id=payload["invoice_id"]), "entries")
    mine = [e for e in entries or [] if e.get("entry_no") == erp_refs.get("document_id")]
    invoice = _invoice(payload, erp)
    if not mine or invoice is None:
        return VerificationResult(False, "the journal cannot be read back from the ERP")
    try:
        debit = sum((number(e["debit"]) for e in mine), Decimal(0))
        credit = sum((number(e["credit"]) for e in mine), Decimal(0))
        revenue = sum((number(e["credit"]) for e in mine if e["account_id"] == "4101"), Decimal(0))
        if money(debit) != money(credit):
            return VerificationResult(False, "the journal is not balanced")
        if money(revenue) != money(number(derived["recognized_twd"])):
            return VerificationResult(False, "the revenue credit differs from the recognised amount")
        receivable = sum((number(e["debit"]) for e in mine if e["account_id"] == "1191"), Decimal(0))
        if money(receivable) != money(number(invoice["total_twd"])):
            return VerificationResult(False, "the receivable debit differs from the invoice total")
        vat = sum((number(e["credit"]) for e in mine if e["account_id"] == "2204"), Decimal(0))
        if money(vat) != money(number(invoice["tax_twd"])):
            return VerificationResult(False, "the output VAT credit differs from the invoice tax")
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the journal amounts cannot be compared")
    return VerificationResult(True)
