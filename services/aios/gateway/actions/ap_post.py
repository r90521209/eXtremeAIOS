"""Action ``ap.post``: post a matched supplier invoice to accounts payable (XAIOS-184).

The payload names only the invoice. The AP open item is the invoice total, the journal (debit accrued payables for the
net amount and input VAT, credit accounts payable) and the budget effect are made inside the ERP write.

Derived facts (the approval gate reads ``amount_twd``): ``amount_twd`` (the invoice total), ``tax_twd`` and
``due_date``. The due date is computed here from the INVOICE date and the payment terms of the purchase order, with
the tenant's due-date rules of XAIOS-153 (``net30`` = invoice date + 30 days; the same function as ``invoice.issue``,
but applied to the invoice date, not to today and not with the receivables default ``eom30``). ``None`` when it cannot
be computed.

The tenant has no period table yet (docs/specs/mock-erp.md, R2R tables): as in ``revenue.recognize`` (D2) every period is
open, so ``period_open`` holds when the posting period, the month of the invoice date, can be determined.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions.invoice_issue import _due_date

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"invoice_id": _TEXT},
    "required": ["invoice_id"],
    "additionalProperties": False,
}


def _invoice(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("supplier_invoice", payload["invoice_id"]), "document")


def _invoice_date(invoice: Mapping[str, Any]) -> date | None:
    try:
        return date.fromisoformat(invoice["invoice_date"])
    except (KeyError, TypeError, ValueError):
        return None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {"amount_twd": None, "tax_twd": None, "due_date": None}
    invoice = _invoice(payload, erp)
    if invoice is None:
        return derived
    try:
        derived.update(amount_twd=money(number(invoice["total_twd"])), tax_twd=money(number(invoice["tax_twd"])))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    order = read(erp.get_document("purchase_order", invoice["po_id"]), "document")
    invoiced_on = _invoice_date(invoice)
    if order is not None and invoiced_on is not None:
        due = _due_date(order.get("payment_terms"), invoiced_on)
        derived["due_date"] = None if due is None else due.isoformat()
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    invoice = _invoice(payload, erp)
    released = invoice is not None and invoice["status"] == "matched" and invoice["payment_block"] is None and bool(
        invoice["match_result"]
    )
    items = read(erp.get_ap_items(invoice_id=payload["invoice_id"]), "items")
    period_known = invoice is not None and _invoice_date(invoice) is not None
    due = derived.get("due_date")
    return [
        InvariantResult(
            "invoice_matched",
            released,
            "" if released else "the invoice does not exist or its match is not released",
        ),
        InvariantResult(
            "not_already_posted", not items, "" if not items else "an AP item exists for the invoice already"
        ),
        InvariantResult(
            "period_open",
            period_known,
            "" if period_known else "the posting period cannot be determined from the invoice date",
        ),
        InvariantResult(
            "due_date_from_po_terms",
            due is not None,
            "" if due is not None else "the due date cannot be computed from the invoice date and the order payment terms",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    invoice = _invoice(payload, erp)
    items = read(erp.get_ap_items(invoice_id=payload["invoice_id"]), "items")
    if invoice is None or not items or len(items) != 1 or items[0]["id"] != erp_refs.get("document_id"):
        return VerificationResult(False, "the AP item cannot be read back from the ERP")
    total = money(number(invoice["total_twd"]))
    item = items[0]
    if money(number(item["original_twd"])) != total or money(number(item["open_twd"])) != total:
        return VerificationResult(False, "the AP open item differs from the invoice total")
    if item["due_date"] != derived.get("due_date") or invoice["status"] != "posted":
        return VerificationResult(False, "the due date differs from the derived due date or the invoice is not posted")
    entries = read(erp.get_gl_entries(reference_id=payload["invoice_id"]), "entries") or []
    debit = sum((number(e["debit"]) for e in entries), Decimal(0))
    credit = sum((number(e["credit"]) for e in entries), Decimal(0))
    payable = sum((number(e["credit"]) for e in entries if e["account_id"] == "2171"), Decimal(0))
    if not entries or money(debit) != money(credit) or money(payable) != total:
        return VerificationResult(False, "the journal is not balanced or does not credit accounts payable with the total")
    return VerificationResult(True)
