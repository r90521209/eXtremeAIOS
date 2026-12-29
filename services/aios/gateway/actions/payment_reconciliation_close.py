"""Action ``payment_reconciliation.close``: prove one order's chain agrees, then close it (XAIOS-185).

Five figures of the order, all in TWD including VAT, computed here from the ERP: the order (its amount plus VAT at
the tenant rate), the accepted goods receipts (quantity at the order price, plus VAT), the supplier invoices, the
amount cleared from accounts payable (original minus open) and the bank debits of the confirmed payments.
``open_difference_twd`` is the sum of the absolute gaps between neighbours; ``bank_debit_twd`` the last figure. Either
is ``None`` when it cannot be computed (``chain_complete`` then fails and the approval point counts it as met).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"po_id": {"type": "string", "minLength": 1}},
    "required": ["po_id"],
    "additionalProperties": False,
}


def _search(erp: Any, doc_type: str, **filters: str) -> list[Mapping[str, Any]]:
    return read(erp.search_documents(doc_type, filters, 100), "documents") or []  # type: ignore[no-any-return]


def _chain(payload: Mapping[str, Any], erp: Any) -> dict[str, Any]:
    """The documents of the order: order, accepted receipts, posted invoices, AP items, payments and statement lines."""
    po_id = payload["po_id"]
    order = read(erp.get_document("purchase_order", po_id), "document")
    receipts = [r for r in _search(erp, "goods_receipt", po_id=po_id) if r["status"] == "accepted"]
    invoices = [i for i in _search(erp, "supplier_invoice", po_id=po_id) if i["status"] == "posted"]
    items = [item for i in invoices for item in read(erp.get_ap_items(invoice_id=i["id"]), "items") or []]
    payments = [
        payment
        for item in items
        for proposal in _search(erp, "payment_proposal", ap_item_id=item["id"])
        for payment in _search(erp, "bank_payment", proposal_id=proposal["id"])
    ]
    lines = [
        line
        for payment in payments
        for line in read(erp.get_bank_statement_lines(payment_id=payment["id"], direction="debit"), "lines") or []
        if line["line_type"] == "transaction"  # an opening balance is never a payment (XAIOS-205)
    ]
    return {"order": order, "receipts": receipts, "invoices": invoices, "items": items, "payments": payments,
            "lines": lines}


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {"open_difference_twd": None, "bank_debit_twd": None}
    found = _chain(payload, erp)
    order = found["order"]
    if order is None:
        return derived
    try:
        rate = number(rules["invoicing"]["vat_rate_pct"])

        def gross(net: Decimal) -> Decimal:
            return money(net) + money(net * rate / 100)

        price = {line["material_id"]: number(line["unit_price"]) for line in order["lines"]}
        figures = [
            gross(number(order["amount_twd"])),
            gross(sum(
                (number(line["qty"]) * price[line["material_id"]] for r in found["receipts"] for line in r["lines"]),
                Decimal(0),
            )),
            money(sum((number(i["total_twd"]) for i in found["invoices"]), Decimal(0))),
            money(sum((number(i["original_twd"]) - number(i["open_twd"]) for i in found["items"]), Decimal(0))),
            money(sum((number(line["amount_twd"]) for line in found["lines"]), Decimal(0))),
        ]
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return derived
    gaps = sum((abs(a - b) for a, b in pairwise(figures)), Decimal(0))
    return {"open_difference_twd": money(gaps), "bank_debit_twd": figures[-1]}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    found = _chain(payload, erp)
    names = {
        "order": "purchase order", "receipts": "accepted goods receipt", "invoices": "posted invoice",
        "items": "AP item", "payments": "bank payment",
    }
    missing = [name for key, name in names.items() if not found[key]]
    complete = not missing and derived.get("open_difference_twd") is not None
    detail = "no " + ", no ".join(missing) + " for the order" if missing else "the difference cannot be computed"
    confirmed = bool(found["payments"]) and all(
        payment["status"] == "confirmed"
        and any(
            line["reference"] == payment["id"] and number(line["amount_twd"]) == number(payment["amount_twd"])
            for line in found["lines"]
        )
        for payment in found["payments"]
    )
    return [
        InvariantResult("chain_complete", complete, "" if complete else detail),
        InvariantResult(
            "bank_confirmed", confirmed, "" if confirmed else "no bank statement line confirms the payment"
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    record = read(erp.get_document("payment_reconciliation", erp_refs.get("document_id")), "document")
    if record is None or record["po_id"] != payload["po_id"] or record["status"] != "closed":
        return VerificationResult(False, "the reconciliation is not in the ERP with status closed for this order")
    items = _chain(payload, erp)["items"]
    if not items or any(number(item["open_twd"]) != 0 for item in items):
        return VerificationResult(False, "the AP item of the order is not cleared")
    return VerificationResult(True)
