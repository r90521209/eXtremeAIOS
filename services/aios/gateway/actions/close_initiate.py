"""Action ``close.initiate``: the cutoff facts of a period close, computed by the gateway (R2R step source_transactions).

Derived facts (the approval gate reads ``unposted_subledger_documents``):

- ``unposted_subledger_documents``: documents of the subledgers (customer invoices without a standing ledger
  entry: none, or reversed, unless the invoice is credited; supplier invoices not posted) dated in the period. The O2C and P2P documents carry no entity: they belong to the parent
  entity, so they count when the parent is in scope. ``None`` when the count cannot be told (more documents than one
  read returns), which the approval point counts as met;
- ``open_operational_cases``: O2C and P2P cases still open in the tracker at the time of the request (accrual
  candidates), ``None`` when they cannot be listed;
- ``prior_period_locked``: the preceding period is locked for every entity in scope.

The agent's payload is only the period and the entities; the close run is created by the ERP. Both must equal the case
facts ``close.period`` and ``close.entities`` given in ``context`` (entities as a set, invariant
``payload_matches_case_scope``); missing or malformed facts fail the invariant.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import posting_stands, read

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # ``context``: derive reads the tracker (open cases), check_invariants the case facts (close scope)

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "period": {"type": "string", "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$"},
        "entities": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1}},
    },
    "required": ["period", "entities"],
    "additionalProperties": False,
}

_READ_LIMIT = 100  # search_documents returns at most this many; a full page may hide more documents
_CASE_LIMIT = 200  # search_items returns at most this many
_OPERATIONAL = ("o2c", "p2p")


def _previous(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year - 1}-12" if month == 1 else f"{year}-{month - 1:02d}"


def _period_end(period: str) -> date:
    year, month = int(period[:4]), int(period[5:])
    return date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)


def _statuses(erp: Any, period: str, entities: list[str]) -> dict[str, str | None]:
    """Status of ``period`` per entity; ``None`` for an entity that has no such period."""
    result: dict[str, str | None] = {}
    for entity in entities:
        periods = read(erp.get_period(period, entity), "periods")
        result[entity] = periods[0]["status"] if periods else None
    return result


def _unposted(payload: Mapping[str, Any], erp: Any) -> int | None:
    period = payload["period"]
    parents = {e["id"] for e in read(erp.get_entities(), "entities") if e["role"] == "parent"}
    if not parents & set(payload["entities"]):
        return 0
    invoices = read(erp.search_documents("invoice", {}, _READ_LIMIT), "documents")
    supplier_invoices = read(erp.search_documents("supplier_invoice", {}, _READ_LIMIT), "documents")
    if len(invoices) >= _READ_LIMIT or len(supplier_invoices) >= _READ_LIMIT:
        return None
    count = 0
    for invoice in invoices:
        if str(invoice["issued_at"])[:7] != period or invoice["status"] == "credited":
            continue  # a credited invoice (XAIOS-243) has nothing left to post
        if not posting_stands(read(erp.get_gl_entries(reference_id=invoice["id"]), "entries")):
            count += 1
    count += sum(1 for s in supplier_invoices if str(s["invoice_date"])[:7] == period and s["status"] != "posted")
    return count


def _open_cases(context: Mapping[str, Any] | None) -> int | None:
    tracker = (context or {}).get("tracker")
    if tracker is None:
        return None
    cases = tracker.search_items("case", ["open"], limit=_CASE_LIMIT)["items"]
    if len(cases) >= _CASE_LIMIT:
        return None
    return sum(1 for case in cases if case.get("process_id") in _OPERATIONAL)


def _scope_mismatch(payload: Mapping[str, Any], context: Mapping[str, Any] | None) -> str:
    """Why the payload is not the scope of the case; empty when it is. Facts that cannot be read never match."""
    facts = context.get("case_facts") if isinstance(context, Mapping) else None
    close = facts.get("close") if isinstance(facts, Mapping) else None
    period = close.get("period") if isinstance(close, Mapping) else None
    entities = close.get("entities") if isinstance(close, Mapping) else None
    if not isinstance(period, str) or not period or not isinstance(entities, list) or not entities \
            or not all(isinstance(entity, str) and entity for entity in entities):
        return "the case facts close.period and close.entities are missing or malformed"
    differences = []
    if payload["period"] != period:
        differences.append(f"the payload period {payload['period']} is not the case period {period}")
    if set(payload["entities"]) != set(entities):
        differences.append(
            f"the payload entities {', '.join(sorted(payload['entities']))} are not the case entities {', '.join(sorted(set(entities)))}")
    return "; ".join(differences)


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    prior = _statuses(erp, _previous(payload["period"]), list(payload["entities"]))
    return {
        "unposted_subledger_documents": _unposted(payload, erp),
        "open_operational_cases": _open_cases(context),
        "prior_period_locked": all(status == "locked" for status in prior.values()),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    period, entities = payload["period"], list(payload["entities"])
    not_open = [f"{entity} ({status or 'no such period'})" for entity, status in _statuses(erp, period, entities).items() if status != "open"]
    ended = _period_end(period) <= erp.today()
    active = [
        run["id"]
        for run in read(erp.search_documents("close_run", {"period": period, "status": "active"}, _READ_LIMIT), "documents")
        if set(run["entities"]) & set(entities)
    ]
    prior = derived.get("prior_period_locked") is True
    mismatch = _scope_mismatch(payload, context)
    return [
        InvariantResult("period_exists_and_open", not not_open, f"the period {period} is not open for: {', '.join(not_open)}" if not_open else ""),
        InvariantResult("period_has_ended", ended, "" if ended else f"the period {period} ends on {_period_end(period)}, which is in the future"),
        InvariantResult("prior_period_locked", prior, "" if prior else f"the period {_previous(period)} is not locked for every entity in scope"),
        InvariantResult("no_other_close_run", not active, f"close run {', '.join(active)} is active for this period and entity" if active else ""),
        InvariantResult("payload_matches_case_scope", not mismatch, mismatch),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    run_id = erp_refs.get("document_id")
    run = read(erp.get_document("close_run", run_id), "document")
    if run is None:
        return VerificationResult(False, "the close run is not in the ERP")
    if run.get("period") != payload["period"] or sorted(run.get("entities") or []) != sorted(payload["entities"]):
        return VerificationResult(False, "the close run does not cover the requested period and entities")
    if run.get("status") != "active":
        return VerificationResult(False, f"the close run status is {run.get('status')!r}, not active")
    for period in read(erp.get_period(payload["period"]), "periods"):
        if period["entity_id"] in payload["entities"] and (period["status"] != "closing" or period["close_run_id"] != run_id):
            return VerificationResult(False, f"the period of {period['entity_id']} is {period['status']!r}, not closing under {run_id}")
    return VerificationResult(True)
