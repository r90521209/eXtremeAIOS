"""Action ``quote.issue``: derived facts and invariants computed by the gateway from the ERP.

The agent proposes only the quoted unit prices; list price, cost, amount, discount and margin
come from the ERP price list and the product master (principle 4).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from aios.common import clock
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "customer_id": _TEXT,
        "payment_terms": _TEXT,
        "valid_until": _TEXT,
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "product_id": _TEXT,
                    "qty": {"type": "number", "exclusiveMinimum": 0},
                    "unit_price": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["product_id", "qty", "unit_price"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["customer_id", "payment_terms", "valid_until", "lines"],
    "additionalProperties": False,
}


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``amount_twd``, ``discount_pct``, ``margin_pct``; ``None`` where a fact cannot be computed."""
    quoted = Decimal(0)
    listed = Decimal(0)
    cost = Decimal(0)
    for line in payload["lines"]:
        qty = number(line["qty"])
        quoted += qty * number(line["unit_price"])
        price = read(erp.get_price(line["product_id"], line["qty"], payload["customer_id"]), "unit_price")
        product = read(erp.get_product(line["product_id"]), "product")
        if price is None or product is None or product.get("std_cost_twd") is None:
            return {"amount_twd": money(quoted), "discount_pct": None, "margin_pct": None}
        listed += qty * number(price)
        cost += qty * number(product["std_cost_twd"])
    if listed <= 0 or quoted <= 0:
        return {"amount_twd": money(quoted), "discount_pct": None, "margin_pct": None}
    return {
        "amount_twd": money(quoted),
        "discount_pct": money((1 - quoted / listed) * 100),
        "margin_pct": money((quoted - cost) / quoted * 100),
    }


def _valid_until_ok(payload: Mapping[str, Any], rules: Mapping[str, Any]) -> tuple[bool, str]:
    try:
        until = date.fromisoformat(payload["valid_until"])
        days = int(rules["pricing"]["quote_validity_days"])
    except (ValueError, KeyError, TypeError):
        return False, "valid_until is not a date (YYYY-MM-DD) or the validity rule is missing"
    today = clock.now().date()
    if until < today or until > today + timedelta(days=days):
        return False, f"valid_until {until} is outside today to {days} days from today"
    return True, ""


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    customer = read(erp.get_customer(payload["customer_id"]), "customer")
    missing = [
        line["product_id"] for line in payload["lines"] if read(erp.get_product(line["product_id"]), "product") is None
    ]
    allowed = (rules.get("payment_terms") or {}).get("allowed") or []
    window_ok, window_detail = _valid_until_ok(payload, rules)
    basis_ok = derived.get("discount_pct") is not None and derived.get("margin_pct") is not None
    return [
        InvariantResult(
            "customer_active",
            customer is not None and customer.get("status") == "active",
            "" if customer is not None and customer.get("status") == "active" else "the customer does not exist or is not active",
        ),
        InvariantResult("products_exist", not missing, f"unknown products: {', '.join(missing)}" if missing else ""),
        InvariantResult(
            "list_price_basis", basis_ok, "" if basis_ok else "no ERP list price or cost for a line, so no discount or margin"
        ),
        InvariantResult(
            "payment_terms_allowed",
            payload["payment_terms"] in allowed,
            "" if payload["payment_terms"] in allowed else f"payment_terms is not one of {allowed}",
        ),
        InvariantResult("validity_window", window_ok, window_detail),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("quotation", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the quotation is not in the ERP")
    if document.get("status") != "issued":
        return VerificationResult(False, f"the quotation status is {document.get('status')!r}, not issued")
    total = sum((number(l["qty"]) * number(l["unit_price"]) for l in document.get("lines") or []), Decimal(0))
    if derived.get("amount_twd") is None or money(total) != money(number(derived["amount_twd"])):
        return VerificationResult(False, f"the quotation amount {money(total)} differs from the derived amount")
    return VerificationResult(True)
