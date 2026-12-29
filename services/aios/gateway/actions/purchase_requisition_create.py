"""Action ``purchase_requisition.create``: the estimate is computed by the gateway, never taken from the payload.

``estimated_amount_twd`` is the sum of quantity times the material's last purchase price (the standard cost
when the material has no purchase price yet). When a material cannot be read the estimate is ``None`` and the
invariant ``estimate_from_erp`` fails.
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
    "properties": {
        "requester_id": _TEXT,
        "cost_center": _TEXT,
        "needed_by": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "justification": {"type": "string"},
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "material_id": _TEXT,
                    "qty": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["material_id", "qty"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["requester_id", "cost_center", "needed_by", "justification", "lines"],
    "additionalProperties": False,
}


def _unit_price(material: Mapping[str, Any]) -> Decimal:
    price = material.get("last_purchase_price_twd")
    return number(material["std_cost_twd"] if price is None else price)


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``estimated_amount_twd`` from ERP prices; ``None`` when a material cannot be read."""
    total = Decimal(0)
    try:
        for line in payload["lines"]:
            material = read(erp.get_material(line["material_id"]), "material")
            if material is None:
                return {"estimated_amount_twd": None}
            total += number(line["qty"]) * _unit_price(material)
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return {"estimated_amount_twd": None}
    return {"estimated_amount_twd": money(total)}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    requester = read(erp.get_requester(payload["requester_id"]), "requester")
    if requester is None:
        active, active_detail = False, "the requester does not exist"
    elif requester.get("status") != "active":
        active, active_detail = False, f"the requester status is {requester.get('status')!r}, not active"
    else:
        active, active_detail = True, ""
    if requester is None:
        valid, valid_detail = False, "the requester does not exist, so the cost center cannot be checked"
    elif payload["cost_center"] not in requester.get("cost_centers", []):
        valid, valid_detail = False, "the requester is not assigned to this cost center"
    elif read(erp.get_budget(payload["cost_center"]), "budget_twd") is None:
        valid, valid_detail = False, "the cost center does not exist"
    else:
        valid, valid_detail = True, ""
    missing = [
        line["material_id"]
        for line in payload["lines"]
        if read(erp.get_material(line["material_id"]), "material") is None
    ]
    estimate = derived.get("estimated_amount_twd")
    return [
        InvariantResult("requester_active", active, active_detail),
        InvariantResult("cost_center_valid", valid, valid_detail),
        InvariantResult("materials_exist", not missing, f"unknown material(s): {', '.join(missing)}" if missing else ""),
        InvariantResult(
            "estimate_from_erp",
            estimate is not None and estimate > 0,
            "" if estimate is not None and estimate > 0 else "the estimate could not be computed from ERP prices",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("purchase_requisition", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the purchase requisition is not in the ERP")
    if document.get("status") != "open":
        return VerificationResult(False, f"the requisition status is {document.get('status')!r}, not open")
    if derived.get("estimated_amount_twd") is None or money(number(document["estimated_amount_twd"])) != money(
        number(derived["estimated_amount_twd"])
    ):
        return VerificationResult(False, "the requisition estimate differs from the derived estimate")
    return VerificationResult(True)
