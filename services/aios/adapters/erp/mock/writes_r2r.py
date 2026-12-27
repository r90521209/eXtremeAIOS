"""Mock ERP write operations of Record-to-Report. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` of config/processes/r2r/actions.yaml. So far (XAIOS-203):
:meth:`R2rErpWriter.start_close_run` (``close.initiate``; the periods of the entities in scope become closing) and
:meth:`R2rErpWriter.record_data_certificate` (``close_data.certify``; the checklist statuses and the completeness are
the gateway's derived facts and are passed in). Every method takes an idempotency key and ``preview`` and runs
through :func:`aios.adapters.erp.mock.write_framework.execute` like the O2C and P2P writes.

The compensations of the catalog are :meth:`R2rErpWriter.cancel_close_run` (the run is cancelled, its periods return to
open) and :meth:`R2rErpWriter.revoke_data_certificate` (the certificate is marked revoked).

Only data integrity is checked here (the period exists and is open, the run is active); the close rules (the
preceding period is locked, the period has ended) belong to the gateway's invariants.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.write_framework import (
    FaultInjector,
    IntegrityRejected,
    execute,
    parse_fault_config,
)
from aios.adapters.erp.mock.writes import OPERATIONS, PREVIEW_ID, _text
from aios.adapters.erp.mock.writes_p2p import (
    P2P_OPERATIONS,
    P2pErpWriter,
    _erp_now,
    _row,
)
from aios.common.ids import new_ulid

__all__ = ["R2R_OPERATIONS", "R2rErpWriter"]

R2R_OPERATIONS = ("start_close_run", "record_data_certificate", "cancel_close_run", "revoke_data_certificate")

_PERIOD = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
_STATUSES = ("obtained", "missing", "not_applicable")


class R2rErpWriter(P2pErpWriter):
    """The O2C and P2P writers plus the R2R writes; the fault configuration knows all three sets of operations."""

    def __init__(self, fail_times: Mapping[str, int] | None = None) -> None:
        # The parent constructors are not called: they would reject an R2R operation name in the fault configuration.
        if fail_times is None:
            section = db.adapter_config().get("fault_injection")
        else:
            section = {"operations": {name: {"fail_times": times} for name, times in fail_times.items()}}
        self._faults = FaultInjector(parse_fault_config(section, (*OPERATIONS, *P2P_OPERATIONS, *R2R_OPERATIONS)))

    def start_close_run(
        self, idempotency_key: str, *, case_id: str, period: str, entities: list[str], preview: bool = False
    ) -> dict[str, Any]:
        """Start the close run of ``period`` for ``entities``; their periods become ``closing`` with the run's id."""
        request = {"case_id": case_id, "period": period, "entities": entities}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            if not isinstance(period, str) or not _PERIOD.match(period):
                raise IntegrityRejected("input", f"period must look like 2026-10, got {period!r}")
            if not isinstance(entities, list) or not entities or not all(isinstance(e, str) and e for e in entities):
                raise IntegrityRejected("input", "entities must be a non-empty list of entity ids")
            if len(set(entities)) != len(entities):
                raise IntegrityRejected("input", "entities must not repeat an entity")
            for entity in entities:
                row = connection.execute(
                    "SELECT status FROM periods WHERE period = ? AND entity_id = ?", (period, entity)
                ).fetchone()
                if row is None:
                    raise IntegrityRejected("reference", f"period {period} of entity {entity!r} does not exist")
                if row[0] != "open":
                    raise IntegrityRejected("state", f"period {period} of entity {entity!r} is {row[0]!r}, not open")
            for existing in connection.execute(
                "SELECT id, entities FROM close_runs WHERE period = ? AND status = 'active'", (period,)
            ):
                if set(json.loads(existing[1])) & set(entities):
                    raise IntegrityRejected("state", f"close run {existing[0]} is active for period {period} already")
            run_id = PREVIEW_ID if preview else f"CR-{new_ulid()}"
            connection.execute(
                "INSERT INTO close_runs (id, case_id, period, entities, status, started_at) VALUES (?, ?, ?, ?, 'active', ?)",
                (run_id, case_id, period, json.dumps(entities), _erp_now(connection)),
            )
            changes = [{"table": "close_runs", "action": "insert", "row": _row(connection, "close_runs", run_id)}]
            for entity in entities:
                connection.execute(
                    "UPDATE periods SET status = 'closing', close_run_id = ? WHERE period = ? AND entity_id = ?",
                    (run_id, period, entity),
                )
                cursor = connection.execute(
                    "SELECT period, entity_id, status, close_run_id, locked_at FROM periods WHERE period = ? AND entity_id = ?",
                    (period, entity),
                )
                record = dict(zip((c[0] for c in cursor.description), cursor.fetchone(), strict=True))
                changes.append({"table": "periods", "action": "update", "row": record})
            return {"document_type": "close_run", "document_id": run_id, "changes": changes}

        return execute("start_close_run", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def record_data_certificate(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        checklist: list[dict[str, str]],
        completeness_pct: Any,
        missing_items: list[str],
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the data certificate of an active close run; checklist and completeness are the gateway's facts."""
        request = {
            "case_id": case_id,
            "close_run_id": close_run_id,
            "checklist": checklist,
            "completeness_pct": str(completeness_pct),
            "missing_items": missing_items,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("close_run_id", close_run_id)
            run = connection.execute("SELECT status FROM close_runs WHERE id = ?", (close_run_id,)).fetchone()
            if run is None:
                raise IntegrityRejected("reference", f"close run {close_run_id!r} does not exist")
            if run[0] != "active":
                raise IntegrityRejected("state", f"close run {close_run_id!r} is {run[0]!r}, not active")
            if not isinstance(checklist, list) or not checklist:
                raise IntegrityRejected("input", "checklist must be a non-empty list of {item, status}")
            for entry in checklist:
                if not isinstance(entry, Mapping) or not isinstance(entry.get("item"), str) or entry.get("status") not in _STATUSES:
                    raise IntegrityRejected("input", f"checklist entry {entry!r} needs an item and a status of {_STATUSES}")
            try:
                completeness = float(completeness_pct)
            except (TypeError, ValueError) as exc:
                raise IntegrityRejected("input", f"completeness_pct must be a number, got {completeness_pct!r}") from exc
            if not isinstance(missing_items, list) or not all(isinstance(m, str) for m in missing_items):
                raise IntegrityRejected("input", "missing_items must be a list of item names")
            certificate_id = PREVIEW_ID if preview else f"DC-{new_ulid()}"
            connection.execute(
                "INSERT INTO data_certificates (id, case_id, close_run_id, items, completeness_pct, missing_items, certified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    certificate_id,
                    case_id,
                    close_run_id,
                    json.dumps([{"item": e["item"], "status": e["status"]} for e in checklist]),
                    completeness,
                    json.dumps(missing_items),
                    _erp_now(connection),
                ),
            )
            return {
                "document_type": "data_certificate",
                "document_id": certificate_id,
                "changes": [
                    {"table": "data_certificates", "action": "insert", "row": _row(connection, "data_certificates", certificate_id)}
                ],
            }

        return execute("record_data_certificate", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def cancel_close_run(self, idempotency_key: str, *, close_run_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``start_close_run``: the run is cancelled and its periods return to ``open``.

        A cancelled run succeeds without a change; a run in any other state than active is refused.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("close_run_id", close_run_id)
            run = connection.execute("SELECT status FROM close_runs WHERE id = ?", (close_run_id,)).fetchone()
            if run is None:
                raise IntegrityRejected("reference", f"close run {close_run_id!r} does not exist")
            if run[0] == "cancelled":
                return {"document_type": "close_run", "document_id": close_run_id, "changes": []}
            if run[0] != "active":
                raise IntegrityRejected("state", f"close run {close_run_id!r} is {run[0]!r} and cannot be cancelled")
            connection.execute("UPDATE close_runs SET status = 'cancelled' WHERE id = ?", (close_run_id,))
            connection.execute(
                "UPDATE periods SET status = 'open', close_run_id = NULL WHERE close_run_id = ? AND status = 'closing'",
                (close_run_id,),
            )
            return {
                "document_type": "close_run",
                "document_id": close_run_id,
                "changes": [{"table": "close_runs", "action": "update", "row": _row(connection, "close_runs", close_run_id)}],
            }

        return execute(
            "cancel_close_run", idempotency_key, {"close_run_id": close_run_id}, apply, preview=preview, faults=self._faults
        )

    def revoke_data_certificate(
        self, idempotency_key: str, *, certificate_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``record_data_certificate``: the certificate is marked revoked (a revoked one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("certificate_id", certificate_id)
            row = connection.execute("SELECT status FROM data_certificates WHERE id = ?", (certificate_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"data certificate {certificate_id!r} does not exist")
            if row[0] == "revoked":
                return {"document_type": "data_certificate", "document_id": certificate_id, "changes": []}
            connection.execute("UPDATE data_certificates SET status = 'revoked' WHERE id = ?", (certificate_id,))
            return {
                "document_type": "data_certificate",
                "document_id": certificate_id,
                "changes": [
                    {"table": "data_certificates", "action": "update", "row": _row(connection, "data_certificates", certificate_id)}
                ],
            }

        return execute(
            "revoke_data_certificate", idempotency_key, {"certificate_id": certificate_id}, apply,
            preview=preview, faults=self._faults,
        )
