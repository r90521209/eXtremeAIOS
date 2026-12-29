"""Action ``quality.record_result``: the quantities are the inspection report's, never the payload (XAIOS-183).

The payload names the goods receipt, the inspection report and the decision. The ERP write moves the accepted
quantity of the report from stock in quality inspection to unrestricted stock and the rejected quantity to blocked
stock. Only ``accept_with_deviation`` needs approval (the approval gate reads ``payload.decision``).

Derived facts: ``accepted_qty``, ``rejected_qty`` and ``report_result``, all from the report; ``None`` when the
report cannot be read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "receipt_id": _TEXT,
        "inspection_report_id": _TEXT,
        "decision": {"enum": ["accept", "reject", "accept_with_deviation"]},
    },
    "required": ["receipt_id", "inspection_report_id", "decision"],
    "additionalProperties": False,
}


def _report(payload: Mapping[str, Any], erp: Any) -> Any:
    return read(erp.get_document("inspection_report", payload["inspection_report_id"]), "document")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    report = _report(payload, erp)
    if report is None:
        return {"accepted_qty": None, "rejected_qty": None, "report_result": None}
    return {
        "accepted_qty": number(report["accepted_qty"]),
        "rejected_qty": number(report["rejected_qty"]),
        "report_result": report["result"],
    }


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    report = _report(payload, erp)
    receipt = read(erp.get_document("goods_receipt", payload["receipt_id"]), "document")
    for_receipt = report is not None and receipt is not None and report["receipt_id"] == receipt["id"]
    result, decision = derived.get("report_result"), payload["decision"]
    matches = (decision == "accept" and result == "pass") or (decision == "reject" and result == "fail") or (
        decision == "accept_with_deviation" and result is not None
    )
    return [
        InvariantResult(
            "report_for_receipt",
            for_receipt,
            "" if for_receipt else "the inspection report does not reference the goods receipt",
        ),
        InvariantResult(
            "decision_matches_report",
            matches,
            "" if matches else f"the decision {decision!r} does not match the inspection result {result!r}",
        ),
        InvariantResult(
            "quantities_from_report",
            report is not None,
            "" if report is not None else "the inspection report cannot be read, so no quantities can be taken",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    report = _report(payload, erp)
    receipt = read(erp.get_document("goods_receipt", payload["receipt_id"]), "document")
    if report is None or receipt is None or report["decision"] != payload["decision"]:
        return VerificationResult(False, "the decision is not recorded on the inspection report")
    if receipt["status"] != ("rejected" if payload["decision"] == "reject" else "accepted"):
        return VerificationResult(False, "the goods receipt status does not follow the decision")
    for line in report["lines"]:
        material = read(erp.get_material(line["material_id"]), "material")
        stock = None if material is None else material["stock"]
        if stock is None or number(stock["unrestricted"]) < number(line["accepted_qty"]) or (
            number(stock["blocked"]) < number(line["rejected_qty"])
        ):
            return VerificationResult(False, f"the stock of {line['material_id']} does not show the inspected quantities")
    return VerificationResult(True)
