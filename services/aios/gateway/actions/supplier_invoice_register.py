"""Action ``supplier_invoice.register``: an inbound invoice becomes a supplier invoice, blocked for payment (XAIOS-184).

The payload names only the inbound document and the purchase order. The ERP write copies the amounts from the inbound
document, so the agent cannot send any. The invoice is outside text until every invariant holds: its supplier is the
order's supplier, and its tax id and remittance bank account equal the vendor master (a different account is the
payment-diversion pattern: the registration is refused, never "fixed"). The vendor master is only read here.

Derived facts (the approval gate reads ``amount_twd``): the three comparisons as booleans, ``duplicate_of`` (the id of
a registered invoice of the same supplier with the same invoice number, or the same amount and date; ``None`` when
there is none), ``vat_arithmetic_ok`` (net plus VAT at the tenant rate equals gross) and ``amount_twd`` (gross).
A comparison that cannot be made is ``False``, so its invariant fails.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read, unwrap

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"inbound_document_id": _TEXT, "po_id": _TEXT},
    "required": ["inbound_document_id", "po_id"],
    "additionalProperties": False,
}

_NONE: dict[str, Any] = {
    "supplier_matches_po": False,
    "tax_id_matches_master": False,
    "bank_account_matches_master": False,
    "duplicate_of": None,
    "vat_arithmetic_ok": False,
    "amount_twd": None,
}


def _documents(payload: Mapping[str, Any], erp: Any) -> tuple[Any, Any, Any]:
    inbound = read(erp.get_document("inbound_invoice", payload["inbound_document_id"]), "document")
    order = read(erp.get_document("purchase_order", payload["po_id"]), "document")
    supplier = None if order is None else read(erp.get_supplier(order["supplier_id"]), "supplier")
    return inbound, order, supplier


def _duplicate(inbound: Mapping[str, Any], erp: Any) -> str | None:
    registered = read(erp.search_documents("supplier_invoice", {"supplier_id": inbound["supplier_id"]}, 100), "documents")
    for invoice in registered or []:
        same_number = invoice["invoice_no"] == inbound["invoice_no"]
        same_amount = money(number(invoice["total_twd"])) == money(number(inbound["gross_twd"])) and (
            invoice["invoice_date"] == inbound["invoice_date"]
        )
        if same_number or same_amount:
            return str(invoice["id"])
    return None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    inbound, order, supplier = _documents(payload, erp)
    if inbound is None or order is None or supplier is None:
        return dict(_NONE)
    try:
        net, tax, gross = (money(number(inbound[k])) for k in ("net_twd", "tax_twd", "gross_twd"))
        vat_ok = net + money(net * number(rules["invoicing"]["vat_rate_pct"]) / 100) == gross and tax == gross - net
        return {
            "supplier_matches_po": inbound["supplier_id"] == order["supplier_id"] and inbound["po_id"] == order["id"],
            "tax_id_matches_master": unwrap(inbound["tax_id"]) == supplier["tax_id"],
            "bank_account_matches_master": unwrap(inbound["bank_account"]) == supplier["bank_account"],
            "duplicate_of": _duplicate(inbound, erp),
            "vat_arithmetic_ok": vat_ok,
            "amount_twd": gross,
        }
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return dict(_NONE)


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    inbound, order, _ = _documents(payload, erp)
    exists = inbound is not None and order is not None and not inbound["registered"]
    if inbound is None:
        exists_detail = "the inbound invoice document does not exist"
    elif order is None:
        exists_detail = "the purchase order does not exist"
    else:
        exists_detail = "the inbound invoice is registered already" if inbound["registered"] else ""
    duplicate = derived.get("duplicate_of")
    return [
        InvariantResult("inbound_document_exists", exists, exists_detail),
        InvariantResult(
            "supplier_matches_po",
            bool(derived["supplier_matches_po"]),
            "" if derived["supplier_matches_po"] else "the invoice supplier is not the supplier of the purchase order",
        ),
        InvariantResult(
            "tax_id_matches_master",
            bool(derived["tax_id_matches_master"]),
            "" if derived["tax_id_matches_master"] else "the tax id on the invoice differs from the vendor master",
        ),
        InvariantResult(
            "bank_account_matches_master",
            bool(derived["bank_account_matches_master"]),
            "" if derived["bank_account_matches_master"] else "the bank account on the invoice differs from the vendor master",
        ),
        InvariantResult(
            "not_duplicate",
            duplicate is None,
            "" if duplicate is None else f"a registered invoice of this supplier is the same invoice: {duplicate}",
        ),
        InvariantResult(
            "vat_arithmetic",
            bool(derived["vat_arithmetic_ok"]),
            "" if derived["vat_arithmetic_ok"] else "net amount plus VAT at the tenant rate does not equal the gross amount",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    invoice = read(erp.get_document("supplier_invoice", erp_refs.get("document_id")), "document")
    if invoice is None:
        return VerificationResult(False, "the supplier invoice is not in the ERP")
    if invoice["source_document_id"] != payload["inbound_document_id"] or invoice["po_id"] != payload["po_id"]:
        return VerificationResult(False, "the supplier invoice does not reference the inbound document and the order")
    if invoice["status"] != "registered" or invoice["payment_block"] != "match_pending":
        return VerificationResult(False, "the supplier invoice is not registered with payment block match_pending")
    amount = derived.get("amount_twd")
    if amount is None or money(number(invoice["total_twd"])) != money(number(amount)):
        return VerificationResult(False, "the invoice total differs from the gross amount of the inbound document")
    return VerificationResult(True)
