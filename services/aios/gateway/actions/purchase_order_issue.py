"""Action ``purchase_order.issue``: lines, prices and payment terms come from the awarded quote, never the payload.

The payload names only the RFQ, the awarded quote and the delivery site. The ERP write copies the supplier, the
prices, the payment terms and the promised date from the quote and takes the quantities from the RFQ.

Derived facts (all read by the approval gate):

- ``amount_twd``: RFQ quantity times quoted unit price over the RFQ lines;
- ``deviates_from_quote``: that amount differs from the quote's own total, or the quote does not cover every RFQ line
  in full (the order would then differ from what the supplier offered);
- ``commitment_covers_amount``: the budget commitment of the requisition is at least the order amount.

A value that cannot be computed is ``None``; a missing fact counts as met in the gate. The invariant
``budget_covers`` is looser than the derived fact: the amount may exceed the commitment by up to
``rules.procurement.po_over_commitment_tolerance_pct``.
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
    "properties": {"rfq_id": _TEXT, "quote_id": _TEXT, "delivery_address": _TEXT},
    "required": ["rfq_id", "quote_id", "delivery_address"],
    "additionalProperties": False,
}

_NONE = {"amount_twd": None, "deviates_from_quote": None, "commitment_covers_amount": None}


def _documents(payload: Mapping[str, Any], erp: Any) -> tuple[Any, Any]:
    rfq = read(erp.get_document("rfq", payload["rfq_id"]), "document")
    quote = read(erp.get_document("supplier_quote", payload["quote_id"]), "document")
    return rfq, quote


def _belongs(rfq: Any, quote: Any) -> bool:
    return rfq is not None and quote is not None and quote["rfq_id"] == rfq["id"]


def _order_lines(rfq: Mapping[str, Any], quote: Mapping[str, Any]) -> list[tuple[Decimal, Decimal]]:
    """(quantity, unit price) of every RFQ line at the quote's price; KeyError when a line is not priced."""
    price = {line["material_id"]: number(line["unit_price"]) for line in quote["lines"]}
    return [(number(line["qty"]), price[line["material_id"]]) for line in rfq["lines"]]


def _amount(rfq: Mapping[str, Any], quote: Mapping[str, Any]) -> Decimal:
    return money(sum((qty * price for qty, price in _order_lines(rfq, quote)), Decimal(0)))


def _commitment(rfq: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    event = read(erp.get_document("sourcing_event", rfq["sourcing_event_id"]), "document")
    found = read(erp.search_documents("budget_commitment", {"requisition_id": event["requisition_id"]}), "documents")
    committed = [c for c in found if c["status"] == "committed"]
    return committed[0] if committed else None


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    rfq, quote = _documents(payload, erp)
    if not _belongs(rfq, quote):
        return dict(_NONE)
    try:
        amount = _amount(rfq, quote)
        offered = money(sum((number(line["qty"]) * number(line["unit_price"]) for line in quote["lines"]), Decimal(0)))
        commitment = _commitment(rfq, erp)
        covers = None if commitment is None else money(number(commitment["amount_twd"])) >= amount
        return {"amount_twd": amount, "deviates_from_quote": amount != offered, "commitment_covers_amount": covers}
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return dict(_NONE)


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    rfq, quote = _documents(payload, erp)
    belongs = _belongs(rfq, quote)
    awarded = belongs and rfq["status"] == "awarded" and rfq["awarded_quote_id"] == quote["id"]
    try:
        priced = belongs and _amount(rfq, quote) > 0
    except (InvalidOperation, KeyError, TypeError, ValueError):
        priced = False
    amount = derived.get("amount_twd")
    commitment = _commitment(rfq, erp) if belongs else None
    if amount is None or commitment is None:
        covered, covered_detail = False, "the amount or the budget commitment of the requisition cannot be determined"
    else:
        limit = number(commitment["amount_twd"]) * (1 + number(rules["procurement"]["po_over_commitment_tolerance_pct"]) / 100)
        covered = number(amount) <= limit
        covered_detail = "" if covered else "the order amount exceeds the budget commitment by more than the tolerance"
    site = read(erp.get_company_site(payload["delivery_address"]), "site")
    duplicate = False
    if belongs:
        event = read(erp.get_document("sourcing_event", rfq["sourcing_event_id"]), "document")
        orders = read(erp.search_documents("purchase_order", {"requisition_id": event["requisition_id"]}), "documents")
        duplicate = any(order["status"] != "cancelled" for order in orders)
    return [
        InvariantResult(
            "quote_awarded", awarded, "" if awarded else "the quote is not the awarded quote of the RFQ"
        ),
        InvariantResult(
            "terms_from_quote",
            bool(priced),
            "" if priced else "the quote does not price every RFQ line; the order terms cannot be taken from it",
        ),
        InvariantResult("budget_covers", covered, covered_detail),
        InvariantResult(
            "delivery_address_registered",
            site is not None,
            "" if site is not None else "the delivery address is not a registered company site; use its site id",
        ),
        InvariantResult(
            "no_duplicate_po",
            not duplicate,
            "" if not duplicate else "the requisition already has a purchase order",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    order = read(erp.get_document("purchase_order", erp_refs.get("document_id")), "document")
    if order is None:
        return VerificationResult(False, "the purchase order is not in the ERP")
    rfq, quote = _documents(payload, erp)
    if not _belongs(rfq, quote):
        return VerificationResult(False, "the RFQ or the quote is not in the ERP")
    if order["status"] != "issued" or order["quote_id"] != quote["id"] or order["supplier_id"] != quote["supplier_id"]:
        return VerificationResult(False, "the purchase order is not issued against the awarded quote")
    if order["payment_terms"] != quote["payment_terms"]:
        return VerificationResult(False, "the payment terms differ from the quote")
    prices = {line["material_id"]: number(line["unit_price"]) for line in quote["lines"]}
    if any(number(line["unit_price"]) != prices.get(line["material_id"]) for line in order["lines"]):
        return VerificationResult(False, "a unit price differs from the quote")
    amount = derived.get("amount_twd")
    if amount is None or money(number(order["amount_twd"])) != money(number(amount)):
        return VerificationResult(False, "the order amount differs from the derived amount")
    return VerificationResult(True)
