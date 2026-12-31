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
    """The parked journals of the run; ``None`` when there may be more than one read returns."""
    found = read(erp.search_journals(run["period"], status="parked", limit=SEARCH_LIMIT), "journals")
    if len(found) >= SEARCH_LIMIT:
        return None
    return [journal for journal in found if journal["close_run_id"] == run["id"]]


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


def close_settings(rules: Mapping[str, Any]) -> Mapping[str, Any]:
    return rules.get("close") or {}


def tenant_list(rules: Mapping[str, Any], name: str) -> list[str] | None:
    """A list of the tenant's close rules; ``None`` when it is missing or not a list of texts."""
    value = close_settings(rules).get(name)
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return value
    return None
