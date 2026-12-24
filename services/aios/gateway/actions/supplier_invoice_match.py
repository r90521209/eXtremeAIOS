"""Action ``supplier_invoice.match``: the three-way match of order, accepted goods receipt and invoice (XAIOS-184).

The payload names only the invoice; the figures are the gateway's. The invoiced quantity is compared with the
quantity the inspection reports of the order's accepted receipts accepted (not with the delivered quantity), the
invoiced unit price with the purchase order unit price, and the invoiced net amount with the accepted quantity at the
order prices. Tolerances are ``rules.invoice_matching`` of the tenant.

Derived facts (the approval gate reads ``within_tolerance``):

- ``accepted_qty``: the accepted quantity of the invoiced materials;
- ``qty_variance``: invoiced minus accepted quantity;
- ``price_variance_pct``: the invoice line price difference from the order price in percent (the largest in size);
- ``amount_variance_twd``: invoiced net amount minus accepted quantity at the order prices;
- ``within_tolerance``: all three variances are within tolerance (a zero variance always is).

A figure that cannot be computed is ``None`` and ``within_tolerance`` is then ``False``: a match that cannot be
assessed needs the finance manager.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"invoice_id": _TEXT},
    "required": ["invoice_id"],
    "additionalProperties": False,
}

_NONE: dict[str, Any] = {
    "qty_variance": None,
    "price_variance_pct": None,
    "amount_variance_twd": None,
    "within_tolerance": False,
    "accepted_qty": None,
}


def _invoice(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("supplier_invoice", payload["invoice_id"]), "document")


def _order(invoice: Mapping[str, Any] | None, erp: Any) -> Any:
    return None if invoice is None else read(erp.get_document("purchase_order", invoice["po_id"]), "document")


def _accepted(order: Mapping[str, Any] | None, erp: Any) -> dict[str, Decimal] | None:
    """Accepted quantity per material from the inspection reports of the order's accepted receipts; ``None`` without one."""
    if order is None:
        return None
    receipts = read(erp.search_documents("goods_receipt", {"po_id": order["id"], "status": "accepted"}, 100), "documents")
    if not receipts:
        return None
    accepted: dict[str, Decimal] = {}
    for receipt in receipts:
        reports = read(erp.search_documents("inspection_report", {"receipt_id": receipt["id"]}, 100), "documents")
        if not reports:
            return None
        for report in reports:
            for line in report["lines"]:
                accepted[line["material_id"]] = accepted.get(line["material_id"], Decimal(0)) + number(line["accepted_qty"])
    return accepted


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    invoice = _invoice(payload, erp)
    order = _order(invoice, erp)
    accepted = _accepted(order, erp)
    if invoice is None or order is None or accepted is None:
        return dict(_NONE)
    try:
        tolerance = rules["invoice_matching"]
        price = {line["material_id"]: number(line["unit_price"]) for line in order["lines"]}
        invoiced: dict[str, Decimal] = {}
        worst_price = Decimal(0)
        for line in invoice["lines"]:
            material = line["material_id"]
            if material not in price or price[material] <= 0:
                return dict(_NONE)  # no order price to compare with
            invoiced[material] = invoiced.get(material, Decimal(0)) + number(line["qty"])
            difference = (number(line["unit_price"]) - price[material]) / price[material] * 100
            worst_price = difference if abs(difference) > abs(worst_price) else worst_price
        materials = set(invoiced)
        accepted_qty = sum((accepted.get(m, Decimal(0)) for m in materials), Decimal(0))
        qty_variance = sum(invoiced.values(), Decimal(0)) - accepted_qty
        expected = sum((accepted.get(m, Decimal(0)) * price[m] for m in materials), Decimal(0))
        amount_variance = money(number(invoice["net_twd"]) - expected)
        qty_limit = accepted_qty * number(tolerance["qty_tolerance_pct"]) / 100
        within = (
            abs(qty_variance) <= qty_limit
            and abs(worst_price) <= number(tolerance["price_tolerance_pct"])
            and abs(amount_variance) <= number(tolerance["amount_tolerance_twd"])
        )
        return {
            "qty_variance": qty_variance,
            "price_variance_pct": money(worst_price),
            "amount_variance_twd": amount_variance,
            "within_tolerance": within,
            "accepted_qty": accepted_qty,
        }
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return dict(_NONE)


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    invoice = _invoice(payload, erp)
    order = _order(invoice, erp)
    accepted = _accepted(order, erp)
    exist = invoice is not None and order is not None and accepted is not None
    if invoice is None:
        exist_detail = "the supplier invoice does not exist"
    elif order is None:
        exist_detail = "the purchase order of the invoice does not exist"
    else:
        exist_detail = "" if accepted is not None else "the order has no accepted goods receipt with an inspection report"
    basis = derived.get("accepted_qty") is not None
    priced = derived.get("price_variance_pct") is not None
    open_block = invoice is not None and invoice["status"] == "registered" and invoice["payment_block"] == "match_pending"
    return [
        InvariantResult("three_documents_exist", exist, exist_detail),
        InvariantResult(
            "quantity_basis",
            basis,
            "" if basis else "the quality-accepted quantity cannot be determined from the inspection reports",
        ),
        InvariantResult(
            "price_basis",
            priced,
            "" if priced else "an invoiced material has no unit price on the purchase order, so prices cannot be compared",
        ),
        InvariantResult(
            "not_already_matched",
            open_block,
            "" if open_block else "the invoice is not blocked with match_pending (matched already or missing)",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    invoice = _invoice(payload, erp)
    if invoice is None or erp_refs.get("document_id") != invoice["id"]:
        return VerificationResult(False, "the supplier invoice cannot be read back from the ERP")
    result = invoice["match_result"]
    if invoice["payment_block"] is not None or invoice["status"] != "matched" or not result:
        return VerificationResult(False, "the payment block is not cleared or the match result is not stored")
    if result["within_tolerance"] != derived.get("within_tolerance"):
        return VerificationResult(False, "the stored match result differs from the derived facts")
    return VerificationResult(True)
