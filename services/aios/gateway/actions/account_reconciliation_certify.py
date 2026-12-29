"""Action ``account_reconciliation.certify``: one listed account of one entity against a source outside the ledger (R2R step 7).

Every amount is computed by the gateway. The agent names the account and the open items that explain the difference;
it never supplies a balance, and the supporting source is the one of the tenant reconciliation list
(``close.reconciliation_list``), read through the adapter:

- ``gl_balance_twd``: the account balance up to the period, signed by the account category;
- ``supporting_balance_twd``: the balance of the listed source (docs/specs/gateway.md);
- ``unexplained_difference_twd`` = ledger balance - supporting balance - selected items; it is never adjusted here,
  a value other than 0 goes to the approval policy;
- ``oldest_item_days``: period end minus item date of the oldest selected item, 0 without items.

A source that cannot be computed leaves the supporting balance empty and fails ``balances_from_erp``; it is never
taken as 0. ``ledger_posted`` also carries the rule every R2R action has: the close run is active, belongs to the
requesting case, includes the entity and the entity's period is closing under it.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from aios.common.errors import ToolError
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import (
    SEARCH_LIMIT,
    close_run,
    close_settings,
    not_closing,
    parked,
    period_end,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "close_run_id": _TEXT,
        "entity_id": _TEXT,
        "account_id": _TEXT,
        "reconciling_item_ids": {"type": "array", "items": _TEXT},
    },
    "required": ["close_run_id", "entity_id", "account_id", "reconciling_item_ids"],
    "additionalProperties": False,
}

_DERIVED = (
    "gl_balance_twd", "supporting_balance_twd", "reconciling_items_twd", "unexplained_difference_twd", "oldest_item_days",
)


def _source(rules: Mapping[str, Any], account_id: str) -> str | None:
    """The supporting source of the account on the tenant reconciliation list; ``None`` when it is not listed."""
    listed = close_settings(rules).get("reconciliation_list")
    for entry in listed if isinstance(listed, list) else []:
        if isinstance(entry, Mapping) and entry.get("account") == account_id:
            against = entry.get("against")
            return against if isinstance(against, str) else None
    return None


def _ledger_balance(payload: Mapping[str, Any], erp: Any, period: str) -> Mapping[str, Any] | None:
    """Balance and open items of the account; ``None`` when the account or the entity is unknown."""
    result = erp.get_account_balance(payload["account_id"], period, payload["entity_id"])
    return None if read(result, "balance") is None else result


def _supporting(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], period: str
) -> tuple[Decimal | None, str]:
    """The supporting balance and why there is none. Any failed read counts as failed, never as 0.

    A temporary ERP error is raised instead, so that the engine keeps an approved request as it is.
    """
    source = _source(rules, payload["account_id"])
    if source is None:
        return None, "the tenant reconciliation list names no source for this account"
    result = erp.get_reconciliation_support(source, period, payload["entity_id"])
    error = result.get("error")
    if error is not None:
        if error.get("code") in ("ERP_UNAVAILABLE", "TIMEOUT"):
            raise ToolError(error["code"], str(error.get("message") or "ERP read failed"))
        return None, f"the supporting source {source} cannot be read ({error.get('code')}): {error.get('message')}"
    return money(number(result["balance_twd"])), ""


def _selected(payload: Mapping[str, Any], balance: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The requested ids that are open items of the account and entity, each once."""
    wanted = set(payload["reconciling_item_ids"])
    return [item for item in balance["open_items"] if item["id"] in wanted]


def _wrong_sign(items: list[Mapping[str, Any]], gap: Decimal) -> str:
    """Why items cannot explain ``gap`` (ledger minus supporting balance): each must have its sign.

    Items of opposite signs could otherwise cancel out to any difference. A gap of 0 needs no item.
    """
    wrong = [item["id"] for item in items if number(item["amount_twd"]) * money(gap) <= 0]
    return f"the sign differs from ledger balance minus supporting balance: {', '.join(wrong)}" if wrong else ""


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    derived: dict[str, Any] = dict.fromkeys(_DERIVED)
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    if run is None:
        return derived
    balance = _ledger_balance(payload, erp, run["period"])
    supporting, _ = _supporting(payload, erp, rules, run["period"])
    derived["supporting_balance_twd"] = supporting
    if balance is None:
        return derived
    items = _selected(payload, balance)
    end = period_end(run["period"])
    ledger = money(number(balance["balance"]))
    total = money(sum((number(item["amount_twd"]) for item in items), Decimal(0)))
    derived["gl_balance_twd"] = ledger
    derived["reconciling_items_twd"] = total
    derived["oldest_item_days"] = max((max((end - date.fromisoformat(i["date"][:10])).days, 0) for i in items), default=0)
    if supporting is not None:
        derived["unexplained_difference_twd"] = money(ledger - supporting - total)
    return derived


def _not_posted(erp: Any, run: Mapping[str, Any]) -> str:
    """Why the batch of the period is not posted (``""`` when it is)."""
    left = parked(erp, run)
    if left is None or left:
        return "parked journals of the period are left: post the batch first"
    posted = read(erp.search_journals(run["period"], status="posted", limit=SEARCH_LIMIT), "journals")
    if not any(j["close_run_id"] == run["id"] and j["batch_id"] for j in posted):
        return "this close run has no posted journal batch for the period"
    return ""


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    entity = payload["entity_id"]
    listed = _source(rules, payload["account_id"]) is not None
    run, ledger = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"), entity)
    if not ledger and run is not None:
        ledger = not_closing(erp, run, entity) or _not_posted(erp, run)

    balances = items = ""
    if run is None:
        balances = items = "the close run does not exist"
    else:
        balance = _ledger_balance(payload, erp, run["period"])
        supporting, balances = _supporting(payload, erp, rules, run["period"])
        if balance is None:
            balances = "the ledger balance of the account and entity cannot be read"
            items = "the open items of the account cannot be read"
        else:
            wanted = payload["reconciling_item_ids"]
            found = {item["id"] for item in _selected(payload, balance)}
            unknown = [item_id for item_id in wanted if item_id not in found]
            if unknown:
                items = (f"not an open item of account {payload['account_id']} and {entity} up to the period end: "
                         f"{', '.join(unknown)}")
            elif len(set(wanted)) != len(wanted):
                items = "a reconciling item is listed more than once"
            elif supporting is not None:
                items = _wrong_sign(_selected(payload, balance), number(balance["balance"]) - supporting)
    if not balances and (derived.get("gl_balance_twd") is None or derived.get("supporting_balance_twd") is None):
        balances = "the balances could not be computed"

    return [
        InvariantResult("account_on_list", listed, "" if listed else "the account is not on the reconciliation list"),
        InvariantResult("balances_from_erp", not balances, balances),
        InvariantResult("items_exist", not items, items),
        InvariantResult("ledger_posted", not ledger, ledger),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    record = read(erp.get_document("reconciliation_certificate", erp_refs.get("document_id")), "document")
    if record is None:
        return VerificationResult(False, "the reconciliation certificate is not in the ERP")
    expected = (payload["close_run_id"], payload["entity_id"], payload["account_id"], "active")
    found = (record["close_run_id"], record["entity_id"], record["account_id"], record["status"])
    if found != expected or record["reconciling_items"] != payload["reconciling_item_ids"]:
        return VerificationResult(False, "the certificate does not match the request")
    for name in _DERIVED:
        if money(number(record[name])) != money(number(derived[name])):
            return VerificationResult(False, f"the recorded {name} differs from the derived value")
    return VerificationResult(True)
