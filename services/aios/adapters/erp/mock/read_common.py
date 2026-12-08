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
    "MAX_LIMIT",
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
    "tool",
    "untrusted",
]

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

# Contract doc_type -> table. Only these three exist in O2C slice A; every other contract
# doc_type is valid but has no data (getdocument: NOT_FOUND, searchdocuments: empty list).
DOC_TABLES: dict[str, str] = {
    "quotation": "quotations",
    "sales_order": "sales_orders",
    "outbox_message": "outbox",
}

# Fixed filter whitelist per doc_type. Column names are written here, never taken from callers.
FILTER_KEYS: dict[str, tuple[str, ...]] = {
    "quotation": ("case_id", "customer_id", "status"),
    "sales_order": ("case_id", "credit_status", "customer_id", "source_document_id", "status"),
    "outbox_message": ("case_id", "customer_id", "related_document_id", "status"),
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


def check_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a non-empty string, got {value!r}")
    return value


def check_str_or_empty(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a string, got {value!r}")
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
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be a number greater than 0, got {value!r}")
    return result


def check_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise ToolError(
            "SCHEMA_VIOLATION",
            f"limit must be an integer from 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}), got {value!r}",
        )
    return value


def check_str_list(name: str, value: Any) -> list[str]:
    """CONTROL: values bound into a statement must be strings."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ToolError("SCHEMA_VIOLATION", f"{name} must be an array of strings, got {value!r}")
    return value


def check_filters(doc_type: str, filters: Any) -> dict[str, str]:
    """CONTROL: keys must be whitelisted for ``doc_type`` and values must be strings."""
    if not isinstance(filters, dict):
        raise ToolError("SCHEMA_VIOLATION", f"filters must be an object, got {filters!r}")
    allowed = FILTER_KEYS.get(doc_type, ())
    for key, value in filters.items():
        if key not in allowed:
            usable = ", ".join(allowed) if allowed else "(none: no data for this doc_type in slice A)"
            raise ToolError(
                "SCHEMA_VIOLATION",
                f"filter key {key!r} is not allowed for {doc_type}; usable keys: {usable}",
            )
        if not isinstance(value, str):
            raise ToolError("SCHEMA_VIOLATION", f"filter {key!r} must be a string, got {value!r}")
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
