"""Action ``report.publish``: publish the revenue report of one accounting period.

Both totals are computed by the gateway from the ERP, never taken from the agent. ``gl_total_twd`` is the 4101
(sales revenue) of the period in the general ledger, credits less debits. ``report_total_twd`` is the total the
report will carry: the ex-VAT amount (``subtotal_twd``) of every invoice whose 4101 lines of the period do not net
to zero (a reversed journal does), read from the invoice documents. The two come from different ERP records (invoices versus journal lines), so the
invariant ``ties_to_gl`` is a real check: a journal that differs from its invoice makes them differ, and a journal
of an unknown invoice leaves the report total ``None``; either way the action is rejected.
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
        "period": {"type": "string", "pattern": r"^\d{4}-\d{2}$"},
        "case_id": {"type": "string", "minLength": 1},
    },
    "required": ["period", "case_id"],
    "additionalProperties": False,
}


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """Either total is ``None`` when it cannot be computed."""
    derived: dict[str, Any] = {"report_total_twd": None, "gl_total_twd": None}
    lines = read(erp.get_gl_entries(period=payload["period"], account_id="4101"), "entries") or []
    try:
        nets: dict[str, Decimal] = {}
        for line in lines:
            reference = line["reference_id"]
            nets[reference] = nets.get(reference, Decimal(0)) + number(line["credit"]) - number(line["debit"])
        derived["gl_total_twd"] = money(sum(nets.values(), Decimal(0)))
        total = Decimal(0)
        for invoice_id, net in nets.items():
            invoice = read(erp.get_document("invoice", invoice_id), "document")
            if invoice is None:
                return derived
            if money(net) != 0:  # a reversed journal leaves no revenue of its invoice
                total += number(invoice["subtotal_twd"])
        derived["report_total_twd"] = money(total)
    except (InvalidOperation, KeyError, TypeError, ValueError):
        pass
    return derived


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    try:
        tied = money(number(derived["report_total_twd"])) == money(number(derived["gl_total_twd"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        tied = False
    return [InvariantResult("ties_to_gl", tied, None if tied else "the report total differs from the GL revenue total")]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    report = read(erp.get_document("revenue_report", erp_refs.get("document_id")), "document")
    if report is None:
        return VerificationResult(False, "the report cannot be read back from the ERP")
    if report.get("period") != payload["period"] or report.get("status") != "published":
        return VerificationResult(False, "the report belongs to another period or is not published")
    try:
        if money(number(report["total_twd"])) != money(number(derived["report_total_twd"])):
            return VerificationResult(False, "the report total differs from the computed one")
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return VerificationResult(False, "the report total cannot be compared")
    return VerificationResult(True)
