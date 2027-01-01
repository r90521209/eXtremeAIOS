"""Helpers shared by the R2R journal and ledger actions (XAIOS-204; not an action: no action type maps to this name)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from aios.gateway.actions._common import number, read

__all__ = [
    "SEARCH_LIMIT",
    "close_run",
    "close_settings",
    "late_postings_since_signoff",
    "line_total",
    "next_period",
    "not_closing",
    "parked",
    "period_end",
    "previous_period",
    "tenant_list",
]

SEARCH_LIMIT = 100  # search_journals returns at most this many; a full page may hide more, so it counts as unknown


def close_run(erp: Any, run_id: Any, case_id: str | None, entity: Any = None) -> tuple[Mapping[str, Any] | None, str]:
    """The close run and why it cannot be used (``""`` when it can).

    Every R2R action needs an active run of the requesting case; ``entity``, when given, must be in the run.
    ``case_id`` is ``None`` only for the read-back after the write, which does not decide ownership.
    """
    run = read(erp.get_document("close_run", run_id), "document")
    if run is None:
        return None, "the close run does not exist"
    if case_id is not None and run.get("case_id") != case_id:
        return run, "the close run belongs to another case"
    if run.get("status") != "active":
        return run, f"the close run status is {run.get('status')!r}, not active"
    if entity is not None and entity not in run["entities"]:
        return run, "the entity is not in the scope of the close run"
    return run, ""


def parked(erp: Any, run: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The batch of the run: its own parked journals of its period, and every parked reversal of that period of an
    entity in its scope, whichever run created it (XAIOS-256; the ERP write selects the same set). ``None`` when there
    may be more parked journals than one read returns."""
    found = read(erp.search_journals(run["period"], status="parked", limit=SEARCH_LIMIT), "journals")
    if len(found) >= SEARCH_LIMIT:
        return None
    return [
        journal for journal in found
        if journal["close_run_id"] == run["id"]
        or (journal["reverses_journal_id"] and journal["entity_id"] in run["entities"])
    ]


def line_total(lines: list[Mapping[str, Any]], side: str) -> Decimal:
    return sum((number(line[side]) for line in lines), Decimal(0))


def previous_period(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year - 1}-12" if month == 1 else f"{year}-{month - 1:02d}"


def next_period(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year + (month == 12)}-{month % 12 + 1:02d}"


def period_end(period: str) -> date:
    """The last calendar day of ``period``."""
    return date.fromisoformat(f"{next_period(period)}-01") - timedelta(days=1)


def not_closing(erp: Any, run: Mapping[str, Any], entity: str) -> str:
    """Why the period of ``entity`` is not closing under the run (``""`` when it is)."""
    periods = read(erp.get_period(run["period"], entity), "periods")
    if not periods or periods[0]["status"] != "closing" or periods[0]["close_run_id"] != run["id"]:
        return f"the period {run['period']} of {entity} is not closing under this run"
    return ""


def late_postings_since_signoff(erp: Any, signoff_id: Any, case_id: str) -> int | None:
    """How far the ledger moved since the sign-off (XAIOS-223; publication and period lock share this).

    Compared per entity of the close run for the period and for all earlier periods together (D60): 0 when every
    position is the recorded one, at least 1 otherwise. ``None``, which never passes, when it cannot be said: no
    active sign-off of this case, another company scope, or a position that is missing.
    """
    signoff = read(erp.get_document("statements_signoff", signoff_id), "document")
    if signoff is None or signoff["status"] != "active" or signoff["case_id"] != case_id:
        return None
    run = read(erp.get_document("close_run", signoff["close_run_id"]), "document")
    if run is None or run["case_id"] != case_id or run["period"] != signoff["period"]:
        return None
    if list(run["entities"]) != [signoff["entity_id"]]:
        return None
    recorded = {(row["entity_id"], row["scope"]): row for row in signoff["gl_position"]}
    if set(recorded) != {(entity, scope) for entity in run["entities"] for scope in ("period", "earlier")}:
        return None
    current: dict[tuple[str, str], Mapping[str, Any]] = {}
    for entity in run["entities"]:
        position = read(erp.get_gl_position(run["period"], entity), "position")
        current.update({(row["entity_id"], row["scope"]): row for row in position or []})
    if set(current) != set(recorded):
        return None
    moved = 0
    for key, then in recorded.items():
        now = current[key]
        if (now["entry_count"], now["max_seq"]) != (then["entry_count"], then["max_seq"]):
            moved += max(abs(now["entry_count"] - then["entry_count"]), 1)
    return moved


def close_settings(rules: Mapping[str, Any]) -> Mapping[str, Any]:
    return rules.get("close") or {}


def tenant_list(rules: Mapping[str, Any], name: str) -> list[str] | None:
    """A list of the tenant's close rules; ``None`` when it is missing or not a list of texts."""
    value = close_settings(rules).get(name)
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return value
    return None
