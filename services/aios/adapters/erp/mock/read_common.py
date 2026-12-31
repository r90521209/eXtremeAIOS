"""Shared parts of the mock ERP read tools: untrusted wrapping, error shapes and the SQL guards.

The read tools run only fixed, parameterized SQL. Everything a caller supplies reaches SQLite
as a bound value; the only text that is ever placed into a statement is a table or column name
taken from the fixed maps in this module. Two guards make that safe, and both are control
chain (tests break each one on purpose):

- :func:`check_filters` / :func:`check_str_list`: filter keys must be in a fixed per-document-type
  whitelist and values must be strings, otherwise ``SCHEMA_VIOLATION``.
- :func:`q`: every table name is qualified with ``main.`` so a TEMP table or view on the
  (read-only) connection cannot shadow a real table.
"""

from __future__ import annotations

import functools
import inspect
import math
import sqlite3
import sys
import traceback
from collections.abc import Callable
from typing import Any

import yaml

from aios.common.errors import CONTRACTS_DIR, ToolError, error_envelope
from aios.common.ids import new_ulid

__all__ = [
    "DEFAULT_LIMIT",
    "DOC_TABLES",
    "FILTER_KEYS",
    "MAX_ECHO_CHARS",
    "MAX_LIMIT",
    "MAX_LIST_ITEMS",
    "MAX_TEXT_CHARS",
    "check_filters",
    "check_limit",
    "check_number",
    "check_optional_str",
    "check_str",
    "check_str_list",
    "check_str_or_empty",
    "contract_doc_types",
    "escape_like",
    "internal_error",
    "q",
    "shown",
    "tool",
    "untrusted",
]

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

# Input size guards (not in the contract). A caller string may be at most MAX_TEXT_CHARS long and
# ``types`` at most MAX_LIST_ITEMS items: larger input would make SQLite raise OperationalError
# (LIKE pattern too complex, too many SQL variables), which the tool wrapper reports as the
# retryable ERP_UNAVAILABLE. Error messages echo at most MAX_ECHO_CHARS characters of a caller value.
MAX_TEXT_CHARS = 1000
MAX_LIST_ITEMS = 100
MAX_ECHO_CHARS = 80

# Contract doc_type -> table. Only these four exist in O2C slice A; every other contract
# doc_type is valid but has no data (getdocument: NOT_FOUND, searchdocuments: empty list).
DOC_TABLES: dict[str, str] = {
    "quotation": "quotations",
    "sales_order": "sales_orders",
    "outbox_message": "outbox",
    "shipment": "shipments",
    "invoice": "invoices",
    "reconciliation": "reconciliations",
    "revenue_report": "revenue_reports",
    "contract": "contracts",  # XAIOS-248
    "production_order": "production_orders",
    "purchase_requisition": "purchase_requisitions",  # P2P (XAIOS-180)
    "budget_commitment": "budget_commitments",
    "sourcing_event": "sourcing_events",  # P2P (XAIOS-181)
    "rfq": "rfqs",
    "supplier_quote": "supplier_quotes",
    "purchase_order": "purchase_orders",  # P2P (XAIOS-182)
    "purchase_contract": "purchase_contracts",  # P2P (XAIOS-249)
    "delivery_note": "delivery_notes",  # P2P (XAIOS-183)
    "goods_receipt": "goods_receipts",
    "inspection_report": "inspection_reports",
    "inbound_invoice": "inbound_invoices",  # P2P (XAIOS-184)
    "supplier_invoice": "supplier_invoices",
    "payment_proposal": "payment_proposals",  # P2P (XAIOS-185)
    "bank_payment": "bank_payments",
    "payment_reconciliation": "payment_reconciliations",
    "close_run": "close_runs",  # R2R (XAIOS-203)
    "data_certificate": "data_certificates",
    "validation_report": "validation_reports",  # R2R (XAIOS-204)
    "subledger_close": "subledger_status",
    "reconciliation_certificate": "reconciliation_certificates",  # R2R (XAIOS-205)
    "disclosure_package": "disclosure_packages",  # R2R (XAIOS-222)
    "statements_signoff": "statements_signoffs",  # R2R (XAIOS-207)
    "audit_package": "audit_packages",  # R2R (XAIOS-253)
    "financial_report": "financial_reports",  # R2R (XAIOS-223)
}

# Fixed filter whitelist per doc_type. Column names are written here, never taken from callers.
FILTER_KEYS: dict[str, tuple[str, ...]] = {
    "quotation": ("case_id", "customer_id", "status"),
    "sales_order": ("case_id", "credit_status", "customer_id", "source_document_id", "status"),
    "outbox_message": ("case_id", "customer_id", "related_document_id", "status", "supplier_id"),
    "shipment": ("case_id", "order_id", "status"),
    "invoice": ("case_id", "order_id", "shipment_id", "status"),
    "reconciliation": ("case_id", "order_id", "status"),
    "revenue_report": ("case_id", "period", "status"),
    "contract": ("case_id", "quote_id", "status"),  # XAIOS-248
    "production_order": ("case_id", "order_id", "status"),
    "purchase_requisition": ("case_id", "requester_id", "cost_center", "status"),
    "budget_commitment": ("case_id", "cost_center", "requisition_id", "status"),
    "sourcing_event": ("case_id", "requisition_id"),
    "rfq": ("case_id", "sourcing_event_id", "status"),
    "supplier_quote": ("case_id", "rfq_id", "supplier_id"),
    "purchase_order": ("case_id", "requisition_id", "rfq_id", "supplier_id", "status"),
    "purchase_contract": ("case_id", "po_id", "status"),  # P2P (XAIOS-249)
    "delivery_note": ("case_id", "po_id", "supplier_id"),
    "goods_receipt": ("case_id", "po_id", "delivery_note_id", "status"),
    "inspection_report": ("case_id", "receipt_id", "result"),
    "inbound_invoice": ("case_id", "po_id", "supplier_id", "invoice_no"),
    "supplier_invoice": ("case_id", "po_id", "supplier_id", "invoice_no", "source_document_id", "status"),
    "payment_proposal": ("case_id", "ap_item_id", "supplier_id", "status"),
    "bank_payment": ("case_id", "proposal_id", "status"),
    "payment_reconciliation": ("case_id", "po_id", "status"),
    "close_run": ("case_id", "period", "status"),  # R2R (XAIOS-203)
    "data_certificate": ("case_id", "close_run_id"),
    "validation_report": ("case_id", "close_run_id", "status"),  # R2R (XAIOS-204)
    "subledger_close": ("case_id", "close_run_id", "subledger", "entity_id", "period", "status"),
    "reconciliation_certificate": ("case_id", "close_run_id", "entity_id", "account_id", "status"),
    "disclosure_package": ("case_id", "close_run_id", "status"),  # R2R (XAIOS-222)
    "statements_signoff": ("case_id", "close_run_id", "status"),  # R2R (XAIOS-207)
    "audit_package": ("case_id", "close_run_id", "status"),  # R2R (XAIOS-253)
    "financial_report": ("case_id", "close_run_id", "period", "status"),  # R2R (XAIOS-223)
}


def contract_doc_types() -> frozenset[str]:
    """Every doc_type the contract lists (all groups)."""
    data = yaml.safe_load((CONTRACTS_DIR / "erp.tools.yaml").read_text(encoding="utf-8"))
    return frozenset(name for names in data["doc_types"].values() for name in names)


def q(table: str) -> str:
    """Qualify a table name with ``main.`` (TEMP tables and views cannot shadow it)."""
    return f"main.{table}"


def untrusted(value: Any) -> dict[str, Any]:
    """Wrap text that originates outside the company; never truncated, rewritten or sanitized."""
    return {"untrusted": value}


def escape_like(text: str) -> str:
    """Escape ``\\``, ``%`` and ``_`` for ``LIKE ? ESCAPE '\\'`` so the text matches literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def shown(value: Any) -> str:
    """Bounded ``repr`` of a caller value for an error message (at most MAX_ECHO_CHARS + 3 chars).

    The cost does not grow with the input: a str is cut before ``repr``; a container is never
    rendered, only described.
    """
    if isinstance(value, str):
        text = repr(value[: MAX_ECHO_CHARS + 1])
        if len(value) <= MAX_ECHO_CHARS and len(text) <= MAX_ECHO_CHARS:
            return text
    elif isinstance(value, (list, tuple, dict, set, frozenset, bytes, bytearray)):
        return f"<{type(value).__name__} of {len(value)} items>"
    else:
        try:
            text = repr(value)
        except Exception:  # noqa: BLE001 - a hostile repr must not break error reporting
            text = f"<{type(value).__name__}>"
        if len(text) <= MAX_ECHO_CHARS:
            return text
    return text[:MAX_ECHO_CHARS] + "..."


def _check_len(name: str, value: str) -> None:
    if len(value) > MAX_TEXT_CHARS:
        raise ToolError(
            "SCHEMA_VIOLATION",
            f"{name} is too long ({len(value)} characters, at most {MAX_TEXT_CHARS}); shorten it and call again",
        )


def check_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a non-empty string, got {shown(value)}")
    _check_len(name, value)
    return value


def check_str_or_empty(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a string, got {shown(value)}")
    _check_len(name, value)
    return value


def check_optional_str(name: str, value: Any) -> str | None:
    return None if value is None else check_str(name, value)


def check_number(name: str, value: Any) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    result = None
    if ok:
        try:
            result = float(value)  # an int beyond the float range raises OverflowError
        except OverflowError:
            result = None
    if result is None or not math.isfinite(result) or result <= 0:
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a number greater than 0, got {shown(value)}")
    return result


def check_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise ToolError(
            "SCHEMA_VIOLATION",
            f"limit must be an integer from 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}), got {shown(value)}",
        )
    return value


def check_str_list(name: str, value: Any) -> list[str]:
    """CONTROL: values bound into a statement must be strings."""
    if not isinstance(value, list):
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be an array of strings, got {shown(value)}")
    if len(value) > MAX_LIST_ITEMS:
        raise ToolError(
            "SCHEMA_VIOLATION",
            f"{name} has too many items ({len(value)}, at most {MAX_LIST_ITEMS}); send fewer and call again",
        )
    for item in value:
        if not isinstance(item, str):
            raise ToolError("SCHEMA_VIOLATION", f"{name} must be an array of strings, got an item {shown(item)}")
        _check_len(f"{name} item", item)
    return value


def check_filters(doc_type: str, filters: Any) -> dict[str, str]:
    """CONTROL: keys must be whitelisted for ``doc_type`` and values must be strings."""
    if not isinstance(filters, dict):
        raise ToolError("SCHEMA_VIOLATION", f"filters must be an object, got {shown(filters)}")
    allowed = FILTER_KEYS.get(doc_type, ())
    for key, value in filters.items():
        if not isinstance(key, str):
            raise ToolError("SCHEMA_VIOLATION", f"filter key must be a string, got {shown(key)}")
        _check_len("filter key", key)
        if key not in allowed:
            usable = ", ".join(allowed) if allowed else "(none: no data for this doc_type in slice A)"
            raise ToolError(
                "SCHEMA_VIOLATION",
                f"filter key {shown(key)} is not allowed for {doc_type}; usable keys: {usable}",
            )
        if not isinstance(value, str):
            raise ToolError("SCHEMA_VIOLATION", f"filter {shown(key)} must be a string, got {shown(value)}")
        _check_len(f"filter {shown(key)}", value)
    return filters


def internal_error(tool_name: str) -> dict[str, Any]:
    """INTERNAL_ERROR for the exception being handled (services-overview section 3, rule 3).

    The caller gets only the words and an incident id; the traceback goes to stderr under that id.
    """
    incident = new_ulid()
    print(f"INTERNAL_ERROR {incident} in tool {tool_name}:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
    return error_envelope("INTERNAL_ERROR", f"內部錯誤 {incident}")


def tool(function: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Turn raised :class:`ToolError` and database failures into the standard error envelope."""

    signature = inspect.signature(function)

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            try:
                signature.bind(*args, **kwargs)
            except TypeError as exc:  # missing or unknown argument
                raise ToolError("SCHEMA_VIOLATION", f"bad arguments: {exc}") from exc
            return function(*args, **kwargs)
        except ToolError as exc:
            if exc.code == "INTERNAL_ERROR":
                return internal_error(function.__name__)
            return exc.to_envelope()
        except sqlite3.OperationalError as exc:
            return ToolError("ERP_UNAVAILABLE", f"ERP database cannot be read: {exc}; retry later").to_envelope()
        except Exception:  # noqa: BLE001 - a tool failure is data, not a stack trace
            return internal_error(function.__name__)

    wrapper.erp_read_tool = True  # how the MCP server recognises an implementation
    return wrapper
