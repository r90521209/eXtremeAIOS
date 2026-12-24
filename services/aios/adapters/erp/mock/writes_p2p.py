"""Mock ERP write operations of Procure-to-Pay. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` of config/processes/p2p/actions.yaml. So far (XAIOS-180):
:meth:`P2pErpWriter.create_purchase_requisition` (``purchase_requisition.create``) and
:meth:`P2pErpWriter.create_budget_commitment` (``budget.commit``; it raises the committed amount of the cost center).
Every method takes an idempotency key and ``preview`` and runs through
:func:`aios.adapters.erp.mock.write_framework.execute` like the O2C writes.

There is deliberately NO function that changes ``suppliers``: the vendor master is maintained outside this
system and only the seed data and scenario setup change it (docs/specs/mock-erp.md, P2P tables).

Only data integrity is checked here; policy (requester authority, budget tolerance) belongs to the gateway.
The estimated amount is the gateway's derived fact and is passed in; the commitment amount is read from the
requisition, so a caller cannot commit a different amount than the requisition estimated.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.write_framework import (
    FaultInjector,
    IntegrityRejected,
    execute,
    parse_fault_config,
)
from aios.adapters.erp.mock.writes import OPERATIONS, PREVIEW_ID, MockErpWriter, _text
from aios.common.ids import canonical_json, new_ulid

__all__ = ["P2P_OPERATIONS", "P2pErpWriter"]

P2P_OPERATIONS = ("create_purchase_requisition", "create_budget_commitment")


def _row(connection: sqlite3.Connection, table: str, document_id: str) -> dict[str, Any]:
    cursor = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (document_id,))
    record = dict(zip((column[0] for column in cursor.description), cursor.fetchone(), strict=True))
    if record.get("lines") is not None:
        record["lines"] = json.loads(record["lines"])
    return record


class P2pErpWriter(MockErpWriter):
    """The O2C writer plus the P2P writes; the fault configuration knows both sets of operations."""

    def __init__(self, fail_times: Mapping[str, int] | None = None) -> None:
        # The parent constructor is not called: it would reject a P2P operation name in the fault configuration.
        if fail_times is None:
            section = db.adapter_config().get("fault_injection")
        else:
            section = {"operations": {name: {"fail_times": times} for name, times in fail_times.items()}}
        self._faults = FaultInjector(parse_fault_config(section, (*OPERATIONS, *P2P_OPERATIONS)))

    def create_purchase_requisition(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        requester_id: str,
        cost_center: str,
        lines: list[dict[str, Any]],
        needed_by: str,
        justification: str,
        estimated_amount_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Create an open purchase requisition; the estimate is the gateway's derived value."""
        request = {
            "case_id": case_id,
            "requester_id": requester_id,
            "cost_center": cost_center,
            "lines": lines,
            "needed_by": needed_by,
            "justification": justification,
            "estimated_amount_twd": str(estimated_amount_twd),
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "requester_id", "cost_center", "needed_by"):
                _text(name, request[name])
            if not isinstance(justification, str):
                raise IntegrityRejected("input", f"justification must be a string, got {justification!r}")
            try:
                estimate = Decimal(str(estimated_amount_twd))
                positive = estimate.is_finite() and estimate > 0
            except InvalidOperation:
                positive = False
            if not positive:
                raise IntegrityRejected("input", f"estimated_amount_twd must be greater than 0, got {estimated_amount_twd!r}")
            if connection.execute("SELECT 1 FROM requesters WHERE id = ?", (requester_id,)).fetchone() is None:
                raise IntegrityRejected("reference", f"requester {requester_id!r} does not exist")
            if connection.execute("SELECT 1 FROM cost_centers WHERE id = ?", (cost_center,)).fetchone() is None:
                raise IntegrityRejected("reference", f"cost center {cost_center!r} does not exist")
            if not isinstance(lines, list) or not lines:
                raise IntegrityRejected("input", "lines must be a non-empty array")
            for index, line in enumerate(lines):
                if not isinstance(line, dict):
                    raise IntegrityRejected("input", f"lines[{index}] must be an object, got {line!r}")
                qty = line.get("qty")
                if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not Decimal(str(qty)) > 0:
                    raise IntegrityRejected("input", f"lines[{index}].qty must be a number greater than 0, got {qty!r}")
                material_id = _text(f"lines[{index}].material_id", line.get("material_id"))
                if connection.execute("SELECT 1 FROM materials WHERE id = ?", (material_id,)).fetchone() is None:
                    raise IntegrityRejected("reference", f"lines[{index}]: material {material_id!r} does not exist")
            requisition_id = PREVIEW_ID if preview else f"PR-{new_ulid()}"
            connection.execute(
                "INSERT INTO purchase_requisitions (id, case_id, requester_id, cost_center, lines, needed_by, "
                "justification, estimated_amount_twd, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')",
                (requisition_id, case_id, requester_id, cost_center, canonical_json(lines), needed_by,
                 justification, float(estimate)),
            )
            return {
                "document_type": "purchase_requisition",
                "document_id": requisition_id,
                "changes": [{"table": "purchase_requisitions", "action": "insert",
                             "row": _row(connection, "purchase_requisitions", requisition_id)}],
            }

        return execute(
            "create_purchase_requisition", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def create_budget_commitment(
        self, idempotency_key: str, *, case_id: str, requisition_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Commit the requisition's estimate against its cost center: one commitment, committed amount raised."""
        request = {"case_id": case_id, "requisition_id": requisition_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("requisition_id", requisition_id)
            requisition = connection.execute(
                "SELECT cost_center, estimated_amount_twd, status FROM purchase_requisitions WHERE id = ?",
                (requisition_id,),
            ).fetchone()
            if requisition is None:
                raise IntegrityRejected("reference", f"requisition {requisition_id!r} does not exist")
            cost_center, amount, status = requisition
            if status != "open":
                raise IntegrityRejected("state", f"requisition {requisition_id!r} is {status!r}, not open")
            if connection.execute(
                "SELECT 1 FROM budget_commitments WHERE requisition_id = ?", (requisition_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"requisition {requisition_id!r} has a budget commitment already")
            commitment_id = PREVIEW_ID if preview else f"BC-{new_ulid()}"
            connection.execute(
                "INSERT INTO budget_commitments (id, case_id, cost_center, requisition_id, amount_twd, status) "
                "VALUES (?, ?, ?, ?, ?, 'committed')",
                (commitment_id, case_id, cost_center, requisition_id, amount),
            )
            connection.execute(
                "UPDATE cost_centers SET committed_twd = committed_twd + ? WHERE id = ?", (amount, cost_center)
            )
            return {
                "document_type": "budget_commitment",
                "document_id": commitment_id,
                "changes": [
                    {"table": "budget_commitments", "action": "insert", "row": _row(connection, "budget_commitments", commitment_id)},
                    {"table": "cost_centers", "action": "update", "row": _row(connection, "cost_centers", cost_center)},
                ],
            }

        return execute(
            "create_budget_commitment", idempotency_key, request, apply, preview=preview, faults=self._faults
        )
