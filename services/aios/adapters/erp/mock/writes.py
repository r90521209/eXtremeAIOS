"""Mock ERP write operations. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` and ``compensation`` of config/processes/o2c/actions.yaml; so far those
of ``quote.issue``: :meth:`MockErpWriter.create_quotation` and
:meth:`MockErpWriter.cancel_quotation`. Every method takes an idempotency key and ``preview``, and
runs through :func:`aios.adapters.erp.mock.write_framework.execute` (see there for guarantees).

The result is ``{"document_type", "document_id", "changes"}`` where ``changes`` lists the rows as
they are after the write (``{"table", "action", "row"}``). A preview returns the same, except that
the id of a document it would create is ``PREVIEW``.

Only data integrity is checked here; policy (payment terms, validity window, prices) belongs to
the gateway.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.write_framework import (
    DatabaseFailure,
    ErpWriteError,
    FaultConfigError,
    FaultInjector,
    IdempotencyConflict,
    InjectedFailure,
    IntegrityRejected,
    execute,
    parse_fault_config,
)
from aios.common.ids import canonical_json, new_ulid

__all__ = [
    "OPERATIONS",
    "PREVIEW_ID",
    "DatabaseFailure",
    "ErpWriteError",
    "FaultConfigError",
    "IdempotencyConflict",
    "InjectedFailure",
    "IntegrityRejected",
    "MockErpWriter",
]

OPERATIONS = ("create_quotation", "cancel_quotation")
PREVIEW_ID = "PREVIEW"


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrityRejected("input", f"{name} must be a non-empty string, got {value!r}")
    return value


def _check_lines(connection: sqlite3.Connection, lines: Any) -> None:
    if not isinstance(lines, list) or not lines:
        raise IntegrityRejected("input", "lines must be a non-empty array")
    for index, line in enumerate(lines):
        if not isinstance(line, dict):
            raise IntegrityRejected("input", f"lines[{index}] must be an object, got {line!r}")
        qty = line.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not Decimal(str(qty)) > 0:
            raise IntegrityRejected("input", f"lines[{index}].qty must be a number greater than 0, got {qty!r}")
        product_id = _text(f"lines[{index}].product_id", line.get("product_id"))
        if connection.execute("SELECT 1 FROM products WHERE id = ?", (product_id,)).fetchone() is None:
            raise IntegrityRejected("reference", f"lines[{index}]: product {product_id!r} does not exist")


def _quotation(connection: sqlite3.Connection, quotation_id: str) -> dict[str, Any] | None:
    cursor = connection.execute(
        "SELECT id, case_id, customer_id, lines, payment_terms, valid_until, status "
        "FROM quotations WHERE id = ?",
        (quotation_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    record = dict(zip((column[0] for column in cursor.description), row, strict=True))
    if record["lines"] is not None:
        record["lines"] = json.loads(record["lines"])
    return record


def _result(quotation_id: str, changes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"document_type": "quotation", "document_id": quotation_id, "changes": changes}


class MockErpWriter:
    """The ERP adapter that can write.

    ``fail_times`` (operation to number of failures) replaces the configured
    ``fault_injection``; when None it is read from the tenant's adapter config. Either way an
    unusable setting raises :class:`FaultConfigError` here.
    """

    def __init__(self, fail_times: Mapping[str, int] | None = None) -> None:
        if fail_times is None:
            section = db.adapter_config().get("fault_injection")
        else:
            section = {"operations": {name: {"fail_times": times} for name, times in fail_times.items()}}
        self._faults = FaultInjector(parse_fault_config(section, OPERATIONS))

    def create_quotation(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        customer_id: str,
        lines: list[dict[str, Any]],
        payment_terms: str,
        valid_until: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Issue a quotation for an active customer."""
        request = {
            "case_id": case_id,
            "customer_id": customer_id,
            "lines": lines,
            "payment_terms": payment_terms,
            "valid_until": valid_until,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "customer_id", "payment_terms", "valid_until"):
                _text(name, request[name])
            row = connection.execute("SELECT status FROM customers WHERE id = ?", (customer_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"customer {customer_id!r} does not exist")
            if row[0] != "active":
                raise IntegrityRejected("state", f"customer {customer_id!r} is {row[0]!r}, not active")
            _check_lines(connection, lines)
            quotation_id = PREVIEW_ID if preview else f"Q-{new_ulid()}"
            connection.execute(
                "INSERT INTO quotations (id, case_id, customer_id, lines, payment_terms, valid_until, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'issued')",
                (quotation_id, case_id, customer_id, canonical_json(lines), payment_terms, valid_until),
            )
            row_after = _quotation(connection, quotation_id)
            return _result(quotation_id, [{"table": "quotations", "action": "insert", "row": row_after}])

        return execute(
            "create_quotation", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def cancel_quotation(
        self, idempotency_key: str, *, quotation_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_quotation``.

        An issued quotation becomes cancelled; an already cancelled one succeeds without a
        change; any other status (accepted, rejected) is refused.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("quotation_id", quotation_id)
            before = _quotation(connection, quotation_id)
            if before is None:
                raise IntegrityRejected("reference", f"quotation {quotation_id!r} does not exist")
            if before["status"] == "cancelled":
                return _result(quotation_id, [])
            if before["status"] != "issued":
                raise IntegrityRejected(
                    "state", f"quotation {quotation_id!r} is {before['status']!r} and cannot be cancelled"
                )
            connection.execute("UPDATE quotations SET status = 'cancelled' WHERE id = ?", (quotation_id,))
            row_after = _quotation(connection, quotation_id)
            return _result(quotation_id, [{"table": "quotations", "action": "update", "row": row_after}])

        return execute(
            "cancel_quotation",
            idempotency_key,
            {"quotation_id": quotation_id},
            apply,
            preview=preview,
            faults=self._faults,
        )
