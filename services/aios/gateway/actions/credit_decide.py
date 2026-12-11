"""Action ``credit.decide``: credit exposure, limit and overdue amount of the order's customer, computed by the gateway.

Known limit: the mock ERP has overdue amounts but no overdue days, so ``overdue_days_max`` is not
implemented (always ``None``). Any overdue amount blocks ``decision: release``; the agent must use
``release_over_limit``, which the approval policy routes to the credit manager.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "order_id": {"type": "string", "minLength": 1},
        "decision": {"type": "string", "enum": ["release", "release_over_limit"]},
        "rationale": {"type": "string"},
    },
    "required": ["order_id", "decision", "rationale"],
    "additionalProperties": False,
}


def _order(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("sales_order", payload["order_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """Exposure (open AR plus this order), limit and overdue amount; ``None`` when order or customer cannot be read."""
    derived: dict[str, Any] = {
        "exposure_twd": None,
        "limit_twd": None,
        "overdue_amount_twd": None,
        "overdue_days_max": None,  # not implemented: the ERP has no overdue days
    }
    order = _order(payload, erp)
    customer = None if order is None else read(erp.get_customer(order["customer_id"]), "customer")
    if order is None or customer is None:
        return derived
    try:
        amount = sum((number(l["qty"]) * number(l["unit_price"]) for l in order["lines"]), Decimal(0))
        derived["exposure_twd"] = money(number(customer["ar_open_twd"]) + amount)
        derived["limit_twd"] = money(number(customer["credit_limit_twd"]))
        derived["overdue_amount_twd"] = money(number(customer["ar_overdue_twd"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return {**derived, "exposure_twd": None, "limit_twd": None, "overdue_amount_twd": None}
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    exposure, limit, overdue = (derived.get(k) for k in ("exposure_twd", "limit_twd", "overdue_amount_twd"))
    if payload["decision"] != "release":
        within, detail = True, ""
    elif exposure is None or limit is None or overdue is None:
        within, detail = False, "the credit position of the order's customer cannot be determined"
    elif overdue > 0:
        within, detail = False, f"the customer has an overdue amount of {overdue}; use release_over_limit"
    elif exposure > limit:
        within, detail = False, f"exposure {exposure} exceeds the limit {limit}; use release_over_limit"
    else:
        within, detail = True, ""
    present = bool(str(payload["rationale"]).strip())
    return [
        InvariantResult("release_within_limit", within, detail),
        InvariantResult("rationale_present", present, "" if present else "the rationale is empty"),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("sales_order", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the sales order is not in the ERP")
    if document.get("credit_status") != "released":
        return VerificationResult(False, f"the credit status is {document.get('credit_status')!r}, not released")
    return VerificationResult(True)
