"""Action ``journal_batch.validate``: the tenant accounting rule set applied to every parked journal (R2R step 4).

The batch is every parked journal of the close run and every parked reversal of its period and entities
(:func:`aios.gateway.actions._r2r.parked`); the rules are ``close.rule_set`` of the business rules, applied
by the gateway against ERP data. A rule id this module does not know fails closed (``rules_from_tenant``), it is
never skipped. Errors reject the simulation; warnings send the action to a person (approval policy).

Error rules:

- ``unbalanced``: no lines, a total that is not positive, or debits, credits and the journal amount differ;
- ``invalid_or_closed_account``: a line's account is unknown or inactive;
- ``wrong_period``: the journal is not of the run's period, its entity is not in the run, or that entity's period is
  not closing under this run;
- ``missing_dimension``: entity, period or a line's account is empty (the dimensions this ledger has);
- ``direct_posting_to_control_account``: a line's account controls a subledger;
- ``duplicate_journal``: another parked or posted journal of the same entity, period and template (for a manual
  journal: of the same lines).

Warning rules:

- ``round_amount_above_materiality``: the amount is above ``materiality_twd`` and a multiple of 1,000;
- ``touches_sensitive_account``: a line's account is in ``sensitive_accounts``;
- ``manual_journal``: the journal has no template;
- ``posted_outside_business_days``: the date of the ERP (simulated) clock is a Saturday or Sunday;
- ``reverses_prior_period_adjustment``: the lines mirror (debit and credit swapped) a posted journal without a
  template of the same entity in the preceding period.

``all_parked_included`` also carries the rule every R2R action has: the close run is active and belongs to the
requesting case. An empty batch fails it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import (
    close_run,
    close_settings,
    line_total,
    parked,
    previous_period,
    tenant_list,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": {"type": "string", "minLength": 1}},
    "required": ["close_run_id"],
    "additionalProperties": False,
}

_Journal = Mapping[str, Any]


def _accounts(journal: _Journal, erp: Any) -> list[Mapping[str, Any] | None]:
    return [
        read(erp.get_gl_account(line["account_id"]), "account") if line.get("account_id") else None
        for line in journal["lines"]
    ]


def _unbalanced(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    debit, credit = line_total(journal["lines"], "debit"), line_total(journal["lines"], "credit")
    return not journal["lines"] or debit <= 0 or not debit == credit == number(journal["amount_twd"])


def _bad_account(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    return any(account is None or not account["is_active"] for account in _accounts(journal, erp))


def _wrong_period(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    if journal["period"] != run["period"] or journal["entity_id"] not in run["entities"]:
        return True
    periods = read(erp.get_period(journal["period"], journal["entity_id"]), "periods")
    return not periods or periods[0]["status"] != "closing" or periods[0]["close_run_id"] != run["id"]


def _missing_dimension(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    return not journal["entity_id"] or not journal["period"] or any(not line.get("account_id") for line in journal["lines"])


def _control_account(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    return any(account is not None and account["control_for"] for account in _accounts(journal, erp))


def _lines(journal: _Journal, *, mirrored: bool = False) -> list[tuple[str, Decimal, Decimal]]:
    sides = ("credit", "debit") if mirrored else ("debit", "credit")
    return sorted((line["account_id"], number(line[sides[0]]), number(line[sides[1]])) for line in journal["lines"])


def _duplicate(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    others = read(erp.search_journals(journal["period"], entity_id=journal["entity_id"], limit=100), "journals")
    for other in others:
        if other["id"] == journal["id"] or other["status"] not in ("parked", "posted"):
            continue
        if other["template_id"] != journal["template_id"]:
            continue
        if journal["template_id"] is not None or _lines(other) == _lines(journal):
            return True
    return False


def _round_amount(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    amount = number(journal["amount_twd"])
    return amount > number(close_settings(rules)["materiality_twd"]) and amount % 1000 == 0


def _sensitive(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    accounts = set(tenant_list(rules, "sensitive_accounts") or [])
    return any(line["account_id"] in accounts for line in journal["lines"])


def _manual(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    return journal["template_id"] is None


def _weekend(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    return erp.today().weekday() >= 5


def _reverses_adjustment(journal: _Journal, run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> bool:
    prior = read(
        erp.search_journals(previous_period(run["period"]), entity_id=journal["entity_id"], status="posted", limit=100),
        "journals",
    )
    return any(other["template_id"] is None and _lines(other, mirrored=True) == _lines(journal) for other in prior)


_RULES: dict[str, Callable[..., bool]] = {
    "unbalanced": _unbalanced,
    "invalid_or_closed_account": _bad_account,
    "wrong_period": _wrong_period,
    "missing_dimension": _missing_dimension,
    "direct_posting_to_control_account": _control_account,
    "duplicate_journal": _duplicate,
    "round_amount_above_materiality": _round_amount,
    "touches_sensitive_account": _sensitive,
    "manual_journal": _manual,
    "posted_outside_business_days": _weekend,
    "reverses_prior_period_adjustment": _reverses_adjustment,
}


def _rule_set(rules: Mapping[str, Any]) -> tuple[list[str], list[str], str]:
    """The tenant's error and warning rule ids, and why they cannot be applied (``""`` when they can)."""
    configured = close_settings(rules).get("rule_set")
    configured = configured if isinstance(configured, Mapping) else {}
    errors, warnings = configured.get("errors"), configured.get("warnings")
    if not isinstance(errors, list) or not errors or not isinstance(warnings, list):
        return [], [], "the tenant accounting rule set is missing"
    unknown = [str(rule) for rule in (*errors, *warnings) if not isinstance(rule, str) or rule not in _RULES]
    if unknown:
        return [], [], f"the gateway cannot apply the tenant rule(s): {', '.join(unknown)}"
    if close_settings(rules).get("materiality_twd") is None or tenant_list(rules, "sensitive_accounts") is None:
        return [], [], "materiality or sensitive accounts are missing from the tenant rules"
    return errors, warnings, ""


def _findings(
    ids: list[str], journals: list[dict[str, Any]], run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[dict[str, str]]:
    return [
        {"journal_id": journal["id"], "rule": rule}
        for journal in journals
        for rule in ids
        if _RULES[rule](journal, run, erp, rules)
    ]


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    journals = parked(erp, run) if run is not None else None
    errors, warning_rules, problem = _rule_set(rules)
    if journals is None or problem:
        return {"journal_count": None if journals is None else len(journals), "error_count": None,
                "warning_count": None, "warnings": None}
    warnings = _findings(warning_rules, journals, run, erp, rules)
    return {
        "journal_count": len(journals),
        "error_count": len(_findings(errors, journals, run, erp, rules)),
        "warning_count": len(warnings),
        "warnings": warnings,
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    run, batch = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"))
    journals = parked(erp, run) if run is not None else None
    if not batch and journals is None:
        batch = "the parked journals cannot be listed completely"
    if not batch and not journals:
        batch = "the close run has no parked journal"
    if not batch and derived.get("journal_count") != len(journals or []):
        batch = "the batch does not hold every parked journal of the close run"
    errors, _, problem = _rule_set(rules)
    clean = derived.get("error_count") == 0
    detail = "the rules could not be applied"
    if not clean and run is not None and journals is not None and not problem:
        found = _findings(errors, journals, run, erp, rules)
        detail = "; ".join(f"{f['journal_id']}: {f['rule']}" for f in found) or detail
    return [
        InvariantResult("all_parked_included", not batch, batch),
        InvariantResult("rules_from_tenant", not problem, problem),
        InvariantResult("no_errors", clean, "" if clean else detail),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    report = read(erp.get_document("validation_report", erp_refs.get("document_id")), "document")
    if report is None:
        return VerificationResult(False, "the validation report is not in the ERP")
    if report.get("close_run_id") != payload["close_run_id"] or report.get("status") != "active":
        return VerificationResult(False, "the validation report is not an active report of this close run")
    if report.get("errors") != [] or money(number(derived["error_count"])) != 0:
        return VerificationResult(False, "the validation report has errors")
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    journals = parked(erp, run) if run is not None else None
    if journals is None:
        return VerificationResult(False, "the parked journals cannot be read back")
    covered = {entry["journal_id"]: entry["content_hash"] for entry in report["journals"]}
    if covered != {journal["id"]: journal["content_hash"] for journal in journals}:
        return VerificationResult(False, "the validation report does not cover exactly the parked journals")
    return VerificationResult(True)
