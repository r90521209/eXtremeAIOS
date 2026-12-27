"""Mock ERP write operations of Record-to-Report. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` of config/processes/r2r/actions.yaml. So far:

- XAIOS-203: :meth:`R2rErpWriter.start_close_run` (``close.initiate``; the periods of the entities in scope become
  closing) and :meth:`R2rErpWriter.record_data_certificate` (``close_data.certify``).
- XAIOS-204: :meth:`R2rErpWriter.park_journal` (``journal.park``; lines and amount come from the calculation basis),
  :meth:`R2rErpWriter.record_validation_report`, :meth:`R2rErpWriter.close_subledger` and
  :meth:`R2rErpWriter.post_journal_batch` (all journals of the batch or none, in one transaction).

Every method takes an idempotency key and ``preview`` and runs through
:func:`aios.adapters.erp.mock.write_framework.execute` like the O2C and P2P writes.

The compensations of the catalog are ``cancel_close_run`` (the run is cancelled, its periods return to open),
``revoke_data_certificate`` (marked revoked), ``delete_parked_journal``, ``discard_validation_report`` (marked
discarded), ``reopen_subledger`` and ``reverse_journal_batch`` (mirrored ledger entries, journals marked reversed).

Only data integrity is checked here (references, states, the basis amount, the validated content); the close rules
(the preceding period is locked, the tenant accounting rules, ...) belong to the gateway's invariants.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.read_tools import journal_content_hash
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

R2R_OPERATIONS = (
    "start_close_run", "record_data_certificate", "cancel_close_run", "revoke_data_certificate",
    "park_journal", "record_validation_report", "close_subledger", "post_journal_batch",
    "delete_parked_journal", "discard_validation_report", "reopen_subledger", "reverse_journal_batch",
)

_PERIOD = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
_STATUSES = ("obtained", "missing", "not_applicable")
_SUBLEDGERS = ("receivables", "payables", "inventory", "fixed_assets")


def _active_run(connection: sqlite3.Connection, close_run_id: str, case_id: str) -> tuple[str, list[str]]:
    """Period and entities of the close run, which must be active and belong to the case that writes."""
    _text("case_id", case_id)
    _text("close_run_id", close_run_id)
    run = connection.execute(
        "SELECT case_id, period, entities, status FROM close_runs WHERE id = ?", (close_run_id,)
    ).fetchone()
    if run is None:
        raise IntegrityRejected("reference", f"close run {close_run_id!r} does not exist")
    if run[0] != case_id:
        raise IntegrityRejected("reference", f"close run {close_run_id!r} belongs to another case")
    if run[3] != "active":
        raise IntegrityRejected("state", f"close run {close_run_id!r} is {run[3]!r}, not active")
    return str(run[1]), list(json.loads(run[2]))


def _closing(connection: sqlite3.Connection, period: str, entity: str, close_run_id: str) -> None:
    row = connection.execute(
        "SELECT status, close_run_id FROM periods WHERE period = ? AND entity_id = ?", (period, entity)
    ).fetchone()
    if row is None or row[0] != "closing" or row[1] != close_run_id:
        raise IntegrityRejected("state", f"period {period} of entity {entity!r} is not closing under {close_run_id}")


def _parked(connection: sqlite3.Connection, close_run_id: str) -> list[dict[str, Any]]:
    """The parked journals of the run, lines parsed, ordered by id."""
    ids = connection.execute(
        "SELECT id FROM journals WHERE close_run_id = ? AND status = 'parked' ORDER BY id", (close_run_id,)
    ).fetchall()
    return [_row(connection, "journals", r[0]) for r in ids]


def _check_journal(connection: sqlite3.Connection, journal: Mapping[str, Any]) -> None:
    """A journal that goes to the ledger balances and uses only active accounts."""
    lines = journal["lines"]
    debit = sum((Decimal(str(line["debit"])) for line in lines), Decimal(0))
    credit = sum((Decimal(str(line["credit"])) for line in lines), Decimal(0))
    if not lines or debit != credit or debit <= 0:
        raise IntegrityRejected("balance", f"journal {journal['id']} does not balance")
    for line in lines:
        account = connection.execute("SELECT is_active FROM gl_accounts WHERE id = ?", (line["account_id"],)).fetchone()
        if account is None or account[0] != 1:
            raise IntegrityRejected("reference", f"account {line['account_id']!r} of {journal['id']} is not active")


def _ledger(
    connection: sqlite3.Connection, entry_no: str, case_id: str, journal: Mapping[str, Any], *, reverse: bool = False
) -> list[dict[str, Any]]:
    """Write the ledger lines of one journal (swapped when ``reverse``); return them as change rows."""
    changes = []
    for line in journal["lines"]:
        record = {
            "entry_no": entry_no,
            "case_id": case_id,
            "period": journal["period"],
            "account_id": line["account_id"],
            "debit": float(line["credit" if reverse else "debit"]),
            "credit": float(line["debit" if reverse else "credit"]),
            "reference_id": journal["id"],
            "entity_id": journal["entity_id"],
        }
        connection.execute(
            "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id, entity_id) "
            "VALUES (:entry_no, :case_id, :period, :account_id, :debit, :credit, :reference_id, :entity_id)",
            record,
        )
        changes.append({"table": "gl_entries", "action": "insert", "row": record})
    return changes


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

    # --- XAIOS-204: recurring journals, validation, subledger close and posting -----------------------------------

    def park_journal(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        entity_id: str,
        template_id: str,
        basis_document_id: str,
        amount_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Park the journal of a recurring template. The lines are built here from the template and its basis;
        ``amount_twd`` is the gateway's derived fact and must equal the basis."""
        request = {
            "case_id": case_id, "close_run_id": close_run_id, "entity_id": entity_id, "template_id": template_id,
            "basis_document_id": basis_document_id, "amount_twd": str(amount_twd),
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if entity_id not in entities:
                raise IntegrityRejected("reference", f"entity {entity_id!r} is not in the close run")
            _closing(connection, period, entity_id, close_run_id)
            template = connection.execute(
                "SELECT basis_type, debit_account, credit_account, entities FROM journal_templates WHERE id = ?",
                (_text("template_id", template_id),),
            ).fetchone()
            if template is None or entity_id not in json.loads(template[3]):
                raise IntegrityRejected("reference", f"template {template_id!r} does not apply to {entity_id!r}")
            basis = connection.execute(
                "SELECT amount_twd FROM calculation_bases WHERE id = ? AND basis_type = ? AND period = ? AND entity_id = ?",
                (basis_document_id, template[0], period, entity_id),
            ).fetchone()
            if basis is None:
                raise IntegrityRejected("reference", f"{basis_document_id!r} is not the calculation basis of the template")
            amount = Decimal(str(basis[0]))
            if amount <= 0 or Decimal(str(amount_twd)) != amount:
                raise IntegrityRejected("state", "the journal amount differs from the calculation basis")
            if connection.execute(
                "SELECT 1 FROM journals WHERE template_id = ? AND entity_id = ? AND period = ? "
                "AND status IN ('parked', 'posted')",
                (template_id, entity_id, period),
            ).fetchone():
                raise IntegrityRejected("state", f"a journal of {template_id} exists for {entity_id} and {period}")
            journal_id = PREVIEW_ID if preview else f"JV-{new_ulid()}"
            lines = [
                {"account_id": template[1], "debit": float(amount), "credit": 0.0},
                {"account_id": template[2], "debit": 0.0, "credit": float(amount)},
            ]
            connection.execute(
                "INSERT INTO journals (id, case_id, close_run_id, entity_id, period, template_id, lines, amount_twd, "
                "status, basis_document_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'parked', ?)",
                (journal_id, case_id, close_run_id, entity_id, period, template_id, json.dumps(lines), float(amount),
                 basis_document_id),
            )
            return {
                "document_type": "journal",
                "document_id": journal_id,
                "changes": [{"table": "journals", "action": "insert", "row": _row(connection, "journals", journal_id)}],
            }

        return execute("park_journal", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def record_validation_report(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        journal_count: int,
        warnings: list[dict[str, str]],
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record a validation without errors: the content hash of every parked journal of the run, and the warnings."""
        request = {"case_id": case_id, "close_run_id": close_run_id, "journal_count": journal_count, "warnings": warnings}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _active_run(connection, close_run_id, case_id)
            journals = _parked(connection, close_run_id)
            if not journals or len(journals) != journal_count:
                raise IntegrityRejected("state", f"the run has {len(journals)} parked journals, not {journal_count}")
            covered = []
            for journal in journals:
                _check_journal(connection, journal)
                covered.append({"journal_id": journal["id"], "content_hash": journal_content_hash(journal)})
            report_id = PREVIEW_ID if preview else f"VR-{new_ulid()}"
            connection.execute(
                "INSERT INTO validation_reports (id, case_id, close_run_id, journals, errors, warnings, status, "
                "validated_at) VALUES (?, ?, ?, ?, '[]', ?, 'active', ?)",
                (report_id, case_id, close_run_id, json.dumps(covered), json.dumps(warnings), _erp_now(connection)),
            )
            return {
                "document_type": "validation_report",
                "document_id": report_id,
                "changes": [
                    {"table": "validation_reports", "action": "insert",
                     "row": _row(connection, "validation_reports", report_id)}
                ],
            }

        return execute("record_validation_report", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def close_subledger(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        entity_id: str,
        subledger: str,
        total_twd: Any,
        control_account_balance_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Close one subledger of one entity for the run's period; total and balance are the gateway's derived facts."""
        request = {
            "case_id": case_id, "close_run_id": close_run_id, "entity_id": entity_id, "subledger": subledger,
            "total_twd": str(total_twd), "control_account_balance_twd": str(control_account_balance_twd),
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if entity_id not in entities:
                raise IntegrityRejected("reference", f"entity {entity_id!r} is not in the close run")
            _closing(connection, period, entity_id, close_run_id)
            if subledger not in _SUBLEDGERS:
                raise IntegrityRejected("reference", f"unknown subledger {subledger!r}")
            account = connection.execute(
                "SELECT id FROM gl_accounts WHERE control_for = ? AND is_active = 1", (subledger,)
            ).fetchone()
            if account is None:
                raise IntegrityRejected("reference", f"subledger {subledger} has no active control account")
            previous = connection.execute(
                "SELECT id, status FROM subledger_status WHERE subledger = ? AND entity_id = ? AND period = ?",
                (subledger, entity_id, period),
            ).fetchone()
            if previous is not None:
                if previous[1] == "closed":
                    raise IntegrityRejected("state", f"subledger {subledger} of {entity_id} is closed for {period}")
                connection.execute("DELETE FROM subledger_status WHERE id = ?", (previous[0],))
            status_id = PREVIEW_ID if preview else f"SL-{new_ulid()}"
            connection.execute(
                "INSERT INTO subledger_status (id, case_id, close_run_id, subledger, entity_id, period, status, "
                "total_twd, control_account_id, control_account_balance_twd, closed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'closed', ?, ?, ?, ?)",
                (status_id, case_id, close_run_id, subledger, entity_id, period, float(total_twd), account[0],
                 float(control_account_balance_twd), _erp_now(connection)),
            )
            return {
                "document_type": "subledger_close",
                "document_id": status_id,
                "changes": [
                    {"table": "subledger_status", "action": "insert", "row": _row(connection, "subledger_status", status_id)}
                ],
            }

        return execute("close_subledger", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def post_journal_batch(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        validation_report_id: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Post every parked journal of the run in one transaction: all of them, unchanged since the report, or none."""
        request = {"case_id": case_id, "close_run_id": close_run_id, "validation_report_id": validation_report_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, _ = _active_run(connection, close_run_id, case_id)
            report = connection.execute(
                "SELECT close_run_id, journals, status FROM validation_reports WHERE id = ?", (validation_report_id,)
            ).fetchone()
            if report is None or report[0] != close_run_id or report[2] != "active":
                raise IntegrityRejected("reference", f"{validation_report_id!r} is not an active report of this run")
            validated = {entry["journal_id"]: entry["content_hash"] for entry in json.loads(report[1])}
            journals = _parked(connection, close_run_id)
            if not journals or validated != {j["id"]: journal_content_hash(j) for j in journals}:
                raise IntegrityRejected("state", "the parked journals differ from the validation report")
            batch_id = PREVIEW_ID if preview else f"JB-{new_ulid()}"
            changes: list[dict[str, Any]] = []
            for journal in journals:
                if journal["period"] != period:
                    raise IntegrityRejected("state", f"journal {journal['id']} is not of the close period {period}")
                _closing(connection, period, journal["entity_id"], close_run_id)
                _check_journal(connection, journal)
                changes += _ledger(connection, journal["id"], case_id, journal)
                connection.execute(
                    "UPDATE journals SET status = 'posted', batch_id = ? WHERE id = ?", (batch_id, journal["id"])
                )
                changes.append({"table": "journals", "action": "update", "row": _row(connection, "journals", journal["id"])})
            return {"document_type": "journal_batch", "document_id": batch_id, "changes": changes}

        return execute("post_journal_batch", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def delete_parked_journal(self, idempotency_key: str, *, journal_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``park_journal``: a parked journal is removed."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("journal_id", journal_id)
            row = connection.execute("SELECT status FROM journals WHERE id = ?", (journal_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"journal {journal_id!r} does not exist")
            if row[0] != "parked":
                raise IntegrityRejected("state", f"journal {journal_id!r} is {row[0]!r}, not parked")
            record = _row(connection, "journals", journal_id)
            connection.execute("DELETE FROM journals WHERE id = ?", (journal_id,))
            return {
                "document_type": "journal",
                "document_id": journal_id,
                "changes": [{"table": "journals", "action": "delete", "row": record}],
            }

        return execute(
            "delete_parked_journal", idempotency_key, {"journal_id": journal_id}, apply,
            preview=preview, faults=self._faults,
        )

    def discard_validation_report(self, idempotency_key: str, *, report_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``record_validation_report``: marked discarded (a discarded one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("report_id", report_id)
            row = connection.execute("SELECT status FROM validation_reports WHERE id = ?", (report_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"validation report {report_id!r} does not exist")
            if row[0] == "discarded":
                return {"document_type": "validation_report", "document_id": report_id, "changes": []}
            connection.execute("UPDATE validation_reports SET status = 'discarded' WHERE id = ?", (report_id,))
            record = _row(connection, "validation_reports", report_id)
            return {
                "document_type": "validation_report",
                "document_id": report_id,
                "changes": [{"table": "validation_reports", "action": "update", "row": record}],
            }

        return execute(
            "discard_validation_report", idempotency_key, {"report_id": report_id}, apply,
            preview=preview, faults=self._faults,
        )

    def reopen_subledger(self, idempotency_key: str, *, subledger_close_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``close_subledger``: the subledger is open again (an open one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("subledger_close_id", subledger_close_id)
            row = connection.execute(
                "SELECT status, period, entity_id FROM subledger_status WHERE id = ?", (subledger_close_id,)
            ).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"subledger close {subledger_close_id!r} does not exist")
            if row[0] == "open":
                return {"document_type": "subledger_close", "document_id": subledger_close_id, "changes": []}
            locked = connection.execute(
                "SELECT 1 FROM periods WHERE period = ? AND entity_id = ? AND status = 'locked'", (row[1], row[2])
            ).fetchone()
            if locked:
                raise IntegrityRejected("state", f"period {row[1]} of entity {row[2]!r} is locked")
            connection.execute("UPDATE subledger_status SET status = 'open' WHERE id = ?", (subledger_close_id,))
            record = _row(connection, "subledger_status", subledger_close_id)
            return {
                "document_type": "subledger_close",
                "document_id": subledger_close_id,
                "changes": [{"table": "subledger_status", "action": "update", "row": record}],
            }

        return execute(
            "reopen_subledger", idempotency_key, {"subledger_close_id": subledger_close_id}, apply,
            preview=preview, faults=self._faults,
        )

    def reverse_journal_batch(self, idempotency_key: str, *, batch_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``post_journal_batch``: mirrored ledger entries; the journals become reversed."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("batch_id", batch_id)
            rows = connection.execute(
                "SELECT id, status FROM journals WHERE batch_id = ? ORDER BY id", (batch_id,)
            ).fetchall()
            if not rows:
                raise IntegrityRejected("reference", f"journal batch {batch_id!r} does not exist")
            changes: list[dict[str, Any]] = []
            for journal_id, status in rows:
                if status == "reversed":
                    continue
                journal = _row(connection, "journals", journal_id)
                if connection.execute(
                    "SELECT 1 FROM periods WHERE period = ? AND entity_id = ? AND status = 'locked'",
                    (journal["period"], journal["entity_id"]),
                ).fetchone():
                    raise IntegrityRejected("state", f"period {journal['period']} of the batch is locked")
                changes += _ledger(connection, f"REV-{journal_id}", journal["case_id"], journal, reverse=True)
                connection.execute("UPDATE journals SET status = 'reversed' WHERE id = ?", (journal_id,))
                changes.append({"table": "journals", "action": "update", "row": _row(connection, "journals", journal_id)})
            return {"document_type": "journal_batch", "document_id": batch_id, "changes": changes}

        return execute(
            "reverse_journal_batch", idempotency_key, {"batch_id": batch_id}, apply, preview=preview, faults=self._faults
        )
