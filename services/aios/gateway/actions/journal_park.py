"""Action ``journal.park``: one recurring journal of a template, its amount computed by the gateway (R2R step 3).

The agent names the template and its calculation basis; it never supplies an amount. Lines and amount come only from
the ERP ``calculation_bases`` entry of the template's ``basis_type`` for the run's period and the entity, and the
payload's ``basis_document_id`` must be exactly that entry. ``manual_lines`` next to a template are not used.

No manual journals in this slice (XAIOS-204): a request without a template is reported as ``is_manual`` and fails
``template_due``, ``amount_from_basis`` and ``manual_needs_support``, so it is rejected and never reaches approval.

``template_due`` also carries the rule every R2R action has: the close run is active, belongs to the requesting case
and includes the entity.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import close_run, line_total, tenant_list

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

_TEXT = {"type": "string", "minLength": 1}
_OPTIONAL_TEXT = {"type": ["string", "null"], "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "close_run_id": _TEXT,
        "entity_id": _TEXT,
        "template_id": _OPTIONAL_TEXT,
        "basis_document_id": _OPTIONAL_TEXT,
        "manual_lines": {"type": ["array", "null"]},
        "supporting_document_id": _OPTIONAL_TEXT,
    },
    "required": ["close_run_id", "entity_id"],
    "additionalProperties": False,
}


def _template(payload: Mapping[str, Any], erp: Any, period: str) -> Mapping[str, Any] | None:
    templates = read(erp.get_journal_templates(period, payload["entity_id"]), "templates")
    return next((t for t in templates if t["id"] == payload.get("template_id")), None)


def _basis(payload: Mapping[str, Any], erp: Any, template: Mapping[str, Any], period: str) -> Mapping[str, Any] | None:
    result = erp.get_calculation_basis(template["basis_type"], period, payload["entity_id"])
    amount = read(result, "amount_twd")
    return None if amount is None else result


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    template = _template(payload, erp, run["period"]) if run is not None else None
    basis = _basis(payload, erp, template, run["period"]) if template is not None else None
    amount = None if basis is None else money(number(basis["amount_twd"]))
    sensitive = tenant_list(rules, "sensitive_accounts")
    touches = None
    if template is not None and sensitive is not None:
        touches = bool({template["debit_account"], template["credit_account"]} & set(sensitive))
    return {
        "amount_twd": amount,
        "is_manual": payload.get("template_id") is None,
        "touches_sensitive_account": touches,
        "basis_amount_twd": amount,
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    entity = payload["entity_id"]
    run, run_problem = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"), entity)
    period = run["period"] if run is not None else None
    manual = payload.get("template_id") is None
    template = _template(payload, erp, period) if period is not None else None
    basis = _basis(payload, erp, template, period) if template is not None and period is not None else None

    due = run_problem
    if not due and manual:
        due = "manual journals are not supported: name a recurring template"
    if not due and (template is None or template["id"] not in (tenant_list(rules, "recurring_templates") or [])):
        due = "the template is not a recurring template due for this entity"
    if not due and template is not None:
        for account_id in (template["debit_account"], template["credit_account"]):
            account = read(erp.get_gl_account(account_id), "account")
            if account is None or not account["is_active"]:
                due = f"account {account_id} of the template is not active"

    from_basis = ""
    if manual:
        from_basis = "there is no template, so there is no calculation basis to compute the amount from"
    elif basis is None:
        from_basis = "no calculation basis exists for the template, period and entity"
    elif payload.get("basis_document_id") != basis["basis_document_id"]:
        from_basis = f"the calculation basis of the template is {basis['basis_document_id']}, not the one requested"
    elif derived.get("amount_twd") is None or number(derived["amount_twd"]) <= 0:
        from_basis = "the calculation basis has no positive amount"

    duplicate = ""
    if period is not None and not manual:
        existing = read(erp.search_journals(period, entity_id=entity, template_id=payload["template_id"]), "journals")
        found = [j["id"] for j in existing if j["status"] in ("parked", "posted")]
        if found:
            duplicate = f"journal {', '.join(found)} exists for this template, entity and period"

    # Both lines of a template journal carry the one basis amount, so it balances exactly when that amount exists.
    balanced = derived.get("amount_twd") is not None and not manual
    return [
        InvariantResult("template_due", not due, due),
        InvariantResult("amount_from_basis", not from_basis, from_basis),
        InvariantResult("not_duplicate", not duplicate, duplicate),
        InvariantResult(
            "manual_needs_support", not manual,
            "manual journals are not supported in this slice" if manual else "",
        ),
        InvariantResult("balanced", balanced, "" if balanced else "no balanced lines can be computed"),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    journal = read(erp.get_journal(erp_refs.get("document_id")), "journal")
    if journal is None:
        return VerificationResult(False, "the journal is not in the ERP")
    if journal["status"] != "parked":
        return VerificationResult(False, f"the journal status is {journal['status']!r}, not parked")
    expected = (payload["close_run_id"], payload["entity_id"], payload["template_id"], payload["basis_document_id"])
    found = (journal["close_run_id"], journal["entity_id"], journal["template_id"], journal["basis_document_id"])
    if found != expected:
        return VerificationResult(False, "the journal does not carry the requested run, entity, template and basis")
    template = _template(payload, erp, journal["period"])
    basis = _basis(payload, erp, template, journal["period"]) if template is not None else None
    if basis is None:
        return VerificationResult(False, "the calculation basis cannot be read back")
    amount = money(number(basis["amount_twd"]))
    totals = (number(journal["amount_twd"]), line_total(journal["lines"], "debit"), line_total(journal["lines"], "credit"))
    if any(money(total) != amount for total in totals):
        return VerificationResult(False, f"the journal amounts differ from the calculation basis {amount}")
    return VerificationResult(True)
