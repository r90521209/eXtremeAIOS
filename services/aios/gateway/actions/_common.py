"""Helpers shared by the action modules (not an action: no action type maps to this name)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from aios.common.errors import ToolError

__all__ = ["money", "number", "period_open", "posting_stands", "read", "shipped_quantities", "unwrap"]

_TWO_PLACES = Decimal("0.01")
SHIPMENT_READ_LIMIT = 100  # the ERP read tool's MAX_LIMIT for search_documents


def money(value: Decimal) -> Decimal:
    """Round to 2 places, half up (amounts and percentages)."""
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def number(value: Any) -> Decimal:
    """A JSON number as an exact Decimal (floats go through their shortest text)."""
    return Decimal(str(value))


def unwrap(value: Any) -> Any:
    """``{"untrusted": text}`` as the text; anything else unchanged."""
    if isinstance(value, Mapping) and set(value) == {"untrusted"}:
        return value["untrusted"]
    return value


def read(result: Mapping[str, Any], key: str) -> Any:
    """The ``key`` of an ERP read result; ``None`` for NOT_FOUND; any other error is raised.

    A ``ToolError`` with ``ERP_UNAVAILABLE`` or ``TIMEOUT`` is handled by the engine; any other
    error code is a fault of the call and ends as ``INTERNAL_ERROR`` there.
    """
    error = result.get("error")
    if error is None:
        return result[key]
    if error.get("code") == "NOT_FOUND":
        return None
    raise ToolError(str(error.get("code")), str(error.get("message") or "ERP read failed"))


def period_open(erp: Any, period: str | None = None, without_clock: str | None = None) -> tuple[bool, str]:
    """Whether the period an O2C or P2P posting lands in takes it, and why not (XAIOS-337); the ERP answers with the
    rule its writes apply. Without ``period``: the month of the ERP clock. Anything but a clear yes is a no."""
    status = read(erp.get_posting_status(period, without_clock), "posting")
    if not isinstance(status, Mapping):
        return False, "the status of the accounting period cannot be read"
    if status.get("open") is True:
        return True, ""
    return False, str(status.get("reason") or "the status of the accounting period cannot be read")


def posting_stands(entries: list[Mapping[str, Any]] | None) -> bool:
    """Whether the ledger lines of one reference still hold a posting: some account has a net balance (XAIOS-232;
    the ERP side is ``aios.adapters.erp.mock.standing``). A journal and its mirrored reversal leave none."""
    nets: dict[str, Decimal] = {}
    for entry in entries or []:
        account = entry["account_id"]
        nets[account] = nets.get(account, Decimal(0)) + number(entry["debit"]) - number(entry["credit"])
    return any(money(net) != 0 for net in nets.values())


def shipped_quantities(erp: Any, order_id: str) -> dict[str, Decimal] | None:
    """Quantity per product in the order's ``released`` or ``delivered`` shipments (D68, D71); ``None`` if unreadable.

    ``search_documents`` has no paging and no truncation flag, so a result as long as the read limit may be cut
    short: it counts as unreadable (fail closed).
    """
    shipments = read(erp.search_documents("shipment", {"order_id": order_id}, SHIPMENT_READ_LIMIT), "documents")
    if shipments is None or len(shipments) >= SHIPMENT_READ_LIMIT:
        return None
    shipped: dict[str, Decimal] = {}
    for shipment in shipments:
        if shipment["status"] in ("released", "delivered"):
            for line in shipment["lines"]:
                shipped[line["product_id"]] = shipped.get(line["product_id"], Decimal(0)) + number(line["qty"])
    return shipped
