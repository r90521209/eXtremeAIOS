"""Action ``adjusting_journal.post``: an accrual from its calculation basis, with its reversal (R2R step 8).

The agent names the adjustment type, the calculation basis and the reason; the gateway decides the amount (the basis
of the type, period and entity) and the accounts (:data:`ADJUSTMENT_ACCOUNTS`, the only place that holds them).

Only ``goods_received_not_invoiced`` is implemented (XAIOS-205). The specification names no accounts for the other
types of the tenant list, so they pass ``type_allowed`` and fail ``amount_from_basis``.

``period_closing`` also carries the rule every R2R action has: the close run is active, belongs to the requesting
case and includes the entity. A ``reconciliation_certificate_id``, when given, must be an active certificate of the
same run and entity.

A basis line may name its delivery note (``delivery_note_id``). ``amount_from_basis`` then fails when a goods receipt
of that note is booked in the ledger in the closing period or earlier: those goods are inventory already (XAIOS-275).
A receipt booked later does not block (the reversal offsets the accrual). A line without the field is not checked.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import (
    SEARCH_LIMIT,
    close_run,
    close_settings,
    line_total,
    next_period,
    not_closing,
    tenant_list,
)

__all__ = ["ADJUSTMENT_ACCOUNTS", "NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

# Adjustment type to (debit account, credit account). Every implemented type is an accrual (it reverses); neither
# account may be a control account (D59: 1215, not 1210).
ADJUSTMENT_ACCOUNTS: dict[str, tuple[str, str]] = {"goods_received_not_invoiced": ("1215", "2179")}

RECEIPT_SEARCH_LIMIT = 100  # the ERP read tool's MAX_LIMIT for search_documents: a full page may be cut short
_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")

_TEXT = {"type": "string", "minLength": 1}
_OPTIONAL_TEXT = {"type": ["string", "null"], "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "close_run_id": _TEXT,
        "entity_id": _TEXT,
        "adjustment_type": _TEXT,
        "basis_document_id": _OPTIONAL_TEXT,
        "reconciliation_certificate_id": _OPTIONAL_TEXT,
        "rationale": {"type": "string"},
    },
    "required": ["close_run_id", "entity_id", "adjustment_type", "rationale"],
    "additionalProperties": False,
}


def _run(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_document("close_run", payload["close_run_id"]), "document")


def _basis(payload: Mapping[str, Any], erp: Any, period: str) -> Mapping[str, Any] | None:
    """The calculation basis of the type, period and entity, when it is the one the payload names."""
    if payload["adjustment_type"] not in ADJUSTMENT_ACCOUNTS:
        return None
    result = erp.get_calculation_basis(payload["adjustment_type"], period, payload["entity_id"])
    if read(result, "amount_twd") is None or result["basis_document_id"] != payload.get("basis_document_id"):
        return None
    return result


def _shifts(payload: Mapping[str, Any], erp: Any, basis: Mapping[str, Any], period: str) -> bool:
    """Whether the entry touches a profit and loss account and a document of its basis is dated outside the period."""
    accounts = [read(erp.get_gl_account(a), "account") for a in ADJUSTMENT_ACCOUNTS[payload["adjustment_type"]]]
    if not any(account is not None and account["category"] in ("revenue", "expense") for account in accounts):
        return False
    return any(str(line.get("received_on", ""))[:7] != period for line in basis["lines"])


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    run = _run(payload, erp)
    basis = _basis(payload, erp, run["period"]) if run is not None else None
    amount = None if basis is None else money(number(basis["amount_twd"]))
    materiality = close_settings(rules).get("materiality_twd")
    accrual = payload["adjustment_type"] in ADJUSTMENT_ACCOUNTS
    return {
        "amount_twd": amount,
        "basis_amount_twd": amount,
        "exceeds_materiality": None if amount is None or materiality is None else amount > number(materiality),
        "shifts_revenue_or_expense_between_periods": (
            None if basis is None or run is None else _shifts(payload, erp, basis, run["period"])
        ),
        "auto_reversal_date": f"{next_period(run['period'])}-01" if accrual and run is not None else None,
    }


def _received(erp: Any, basis: Mapping[str, Any], period: str) -> str:
    """Why the lines that name a delivery note cannot be accrued in ``period`` (``""`` when they can).

    The period of a receipt is that of its ledger entries: where the inventory was really booked. Whatever cannot be
    read completely counts against the accrual.
    """
    lines = basis.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, Mapping) for line in lines):
        return "the lines of the calculation basis cannot be read"
    booked: list[str] = []
    for line in lines:
        if "delivery_note_id" not in line:
            continue
        note_id = line["delivery_note_id"]
        if not isinstance(note_id, str) or not note_id.strip():
            return "a line of the calculation basis names no readable delivery note"
        if read(erp.get_document("delivery_note", note_id), "document") is None:
            return f"delivery note {note_id} of the calculation basis does not exist"
        receipts = read(
            erp.search_documents("goods_receipt", {"delivery_note_id": note_id}, RECEIPT_SEARCH_LIMIT), "documents"
        )
        if receipts is None or len(receipts) >= RECEIPT_SEARCH_LIMIT:
            return f"the goods receipts of delivery note {note_id} cannot be listed completely"
        for receipt in receipts:
            entries = read(erp.get_gl_entries(reference_id=receipt["id"]), "entries")
            periods = [str(entry.get("period")) for entry in entries or []]
            if not periods or not all(_PERIOD.fullmatch(p) for p in periods):
                return f"the ledger entries of goods receipt {receipt['id']} of delivery note {note_id} cannot be read"
            if min(periods) <= period:
                booked.append(note_id)
    if booked:
        return (f"delivery note {', '.join(sorted(set(booked)))} has a goods receipt booked in {period} or earlier: "
                "the goods are in inventory already and cannot be accrued")
    return ""


def _from_basis(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, run: Mapping[str, Any] | None
) -> str:
    """Why the amount and lines cannot be computed (``""`` when they can)."""
    kind = payload["adjustment_type"]
    if kind not in ADJUSTMENT_ACCOUNTS:
        return (f"adjustment type {kind} is not implemented: the specification names no debit and credit account "
                "for it")
    if run is None:
        return "the close run does not exist"
    basis = _basis(payload, erp, run["period"])
    if basis is None:
        return "the calculation basis named is not the one of this type, period and entity"
    if derived.get("amount_twd") is None or number(derived["amount_twd"]) <= 0:
        return "the calculation basis has no positive amount"
    received = _received(erp, basis, run["period"])
    if received:
        return received
    for account_id in ADJUSTMENT_ACCOUNTS[kind]:
        account = read(erp.get_gl_account(account_id), "account")
        if account is None or not account["is_active"]:
            return f"account {account_id} is not active"
        if account["control_for"]:
            return f"account {account_id} controls a subledger"
    certificate_id = payload.get("reconciliation_certificate_id")
    if certificate_id is not None:
        certificate = read(erp.get_document("reconciliation_certificate", certificate_id), "document")
        if certificate is None or (certificate["close_run_id"], certificate["entity_id"], certificate["status"]) != (
            run["id"], payload["entity_id"], "active"
        ):
            return "the reconciliation certificate is not an active certificate of this close run and entity"
    return ""


def _duplicate(payload: Mapping[str, Any], erp: Any, run: Mapping[str, Any]) -> str:
    """The live adjusting journal of the same type, basis, entity and period (``""`` when there is none)."""
    found = read(erp.search_journals(run["period"], entity_id=payload["entity_id"], limit=SEARCH_LIMIT), "journals")
    if len(found) >= SEARCH_LIMIT:
        return "the journals of the period cannot be listed completely"
    same = [
        j["id"] for j in found
        if j["status"] in ("parked", "posted")
        and (j["adjustment_type"], j["basis_document_id"]) == (payload["adjustment_type"], payload.get("basis_document_id"))
    ]
    return f"adjusting journal {', '.join(same)} exists for this type, basis, entity and period" if same else ""


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    entity = payload["entity_id"]
    run, closing = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"), entity)
    if not closing and run is not None:
        closing = not_closing(erp, run, entity)
    allowed = payload["adjustment_type"] in (tenant_list(rules, "adjustment_types_allowed") or [])
    from_basis = _from_basis(payload, derived, erp, run)
    reversal = derived.get("auto_reversal_date")
    reverses = run is not None and reversal == f"{next_period(run['period'])}-01"
    duplicate = _duplicate(payload, erp, run) if run is not None else "the close run does not exist"
    basis_id = payload.get("basis_document_id")
    cites = bool(basis_id) and basis_id in payload["rationale"]

    return [
        InvariantResult("type_allowed", allowed, "" if allowed else "the adjustment type is not on the tenant list"),
        InvariantResult("amount_from_basis", not from_basis, from_basis),
        InvariantResult("accrual_reverses", reverses, "" if reverses else "there is no reversal date in the next period"),
        InvariantResult("not_duplicate", not duplicate, duplicate),
        InvariantResult(
            "rationale_present", cites, "" if cites else "the rationale must cite the calculation basis document"
        ),
        InvariantResult("period_closing", not closing, closing),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    journal = read(erp.get_journal(erp_refs.get("document_id")), "journal")
    if journal is None or journal["status"] != "posted":
        return VerificationResult(False, "the adjusting journal is not posted in the ERP")
    expected = (payload["close_run_id"], payload["entity_id"], payload["adjustment_type"], payload["basis_document_id"],
                derived["auto_reversal_date"])
    found = (journal["close_run_id"], journal["entity_id"], journal["adjustment_type"], journal["basis_document_id"],
             journal["auto_reversal_date"])
    if found != expected:
        return VerificationResult(False, "the journal does not carry the requested run, entity, type, basis and date")
    debit_account, credit_account = ADJUSTMENT_ACCOUNTS[payload["adjustment_type"]]
    amount = money(number(derived["amount_twd"]))
    entries = read(erp.get_gl_entries(reference_id=journal["id"]), "entries")
    posted = sorted((e["account_id"], money(number(e["debit"])), money(number(e["credit"]))) for e in entries)
    zero = money(Decimal(0))
    if posted != sorted([(debit_account, amount, zero), (credit_account, zero, amount)]):
        return VerificationResult(False, "the ledger entries differ from the calculation basis")
    later = read(
        erp.search_journals(next_period(journal["period"]), entity_id=journal["entity_id"], limit=SEARCH_LIMIT),
        "journals",
    )
    reversals = [j for j in later if j["reverses_journal_id"] == journal["id"]]
    if len(reversals) != 1 or reversals[0]["status"] != "parked" or line_total(reversals[0]["lines"], "debit") != amount:
        return VerificationResult(False, "there is no parked reversal of the amount in the next period")
    if read(erp.get_trial_balance(journal["period"], journal["entity_id"]), "balanced") is not True:
        return VerificationResult(False, "the trial balance is not balanced")
    return VerificationResult(True)
