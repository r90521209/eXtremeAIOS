"""Mock ERP write operations of Record-to-Report. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` of config/processes/r2r/actions.yaml. So far:

- XAIOS-203: :meth:`R2rErpWriter.start_close_run` (``close.initiate``; the periods of the entities in scope become
  closing) and :meth:`R2rErpWriter.record_data_certificate` (``close_data.certify``).
- XAIOS-204: :meth:`R2rErpWriter.park_journal` (``journal.park``; lines and amount come from the calculation basis),
  :meth:`R2rErpWriter.record_validation_report`, :meth:`R2rErpWriter.close_subledger` and
  :meth:`R2rErpWriter.post_journal_batch` (all journals of the batch or none, in one transaction).
- XAIOS-205: :meth:`R2rErpWriter.record_reconciliation_certificate` and :meth:`R2rErpWriter.post_adjusting_journal`
  (the posted journal and its parked reversal in the next period, in one transaction).
- XAIOS-228: :meth:`R2rErpWriter.generate_financial_statements` (the version and its ledger position, in one
  transaction); its compensation :meth:`R2rErpWriter.discard_statements_version` marks the version discarded.
- XAIOS-222: :meth:`R2rErpWriter.create_disclosure_package` (schedules computed here, in the transaction); its
  compensation :meth:`R2rErpWriter.discard_disclosure_package` marks the package discarded.
- XAIOS-207: :meth:`R2rErpWriter.record_statements_signoff` (statements and schedules computed again, then the
  sign-off and its ledger position, in one transaction); its compensation
  :meth:`R2rErpWriter.revoke_statements_signoff` marks the sign-off revoked and, in the same transaction, discards the
  audit packages that rest on it.
- XAIOS-253: :meth:`R2rErpWriter.create_audit_package` (the gateway's index, checked against the books in the
  transaction); its compensation :meth:`R2rErpWriter.discard_audit_package` marks the package discarded.
- XAIOS-223: :meth:`R2rErpWriter.publish_financial_report` and :meth:`R2rErpWriter.lock_period` (the periods become
  locked, the close run completed). Neither has a compensation.

Every method takes an idempotency key and ``preview`` and runs through
:func:`aios.adapters.erp.mock.write_framework.execute` like the O2C and P2P writes.

The compensations of the catalog are ``cancel_close_run`` (the run is cancelled, its periods return to open),
``revoke_data_certificate`` (marked revoked), ``delete_parked_journal``, ``discard_validation_report`` (marked
discarded), ``reopen_subledger``, ``reverse_journal_batch`` (mirrored ledger entries, journals marked reversed, the
reversal of an adjusting journal parked again),
``revoke_reconciliation_certificate`` (marked revoked) and ``reverse_adjusting_journal`` (mirrored ledger entries,
journal marked reversed, parked reversal removed).

Only data integrity is checked here (references, states, the basis amount, the validated content); the close rules
(the preceding period is locked, the tenant accounting rules, ...) belong to the gateway's invariants.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.read_tools import (
    REFERENCE_PATTERN,
    SCHEDULE_NAMES,
    _trial_lines,
    account_mapping,
    calculate_disclosure,
    calculate_statements,
    disclosure_content_hash,
    gl_position,
    journal_content_hash,
    signed_content_hash,
    statement_references,
    statements_content_hash,
)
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
from aios.common.errors import ToolError
from aios.common.ids import canonical_json, new_ulid

__all__ = ["R2R_OPERATIONS", "R2rErpWriter"]

R2R_OPERATIONS = (
    "start_close_run", "record_data_certificate", "cancel_close_run", "revoke_data_certificate",
    "park_journal", "record_validation_report", "close_subledger", "post_journal_batch",
    "delete_parked_journal", "discard_validation_report", "reopen_subledger", "reverse_journal_batch",
    "record_reconciliation_certificate", "post_adjusting_journal", "revoke_reconciliation_certificate",
    "reverse_adjusting_journal", "generate_financial_statements", "discard_statements_version",
    "create_disclosure_package", "discard_disclosure_package", "record_statements_signoff",
    "revoke_statements_signoff", "create_audit_package", "discard_audit_package", "publish_financial_report",
    "lock_period",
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
    """The batch of the run: its own parked journals of its period, and every parked reversal of that period of an
    entity in its scope, whichever run created it (XAIOS-256). Lines parsed, ordered by id.

    A parked reversal of an adjusting journal carries the run that created it but belongs to the next period, so the
    run that created it does not post it; the close of the next period does. Any other journal another run left
    parked stays out. The gateway selects the same set (``aios.gateway.actions._r2r.parked``).
    """
    ids = connection.execute(
        "SELECT j.id FROM journals j JOIN close_runs r ON r.id = ? "
        "WHERE j.status = 'parked' AND j.period = r.period AND (j.close_run_id = r.id "
        "OR (j.reverses_journal_id IS NOT NULL AND j.entity_id IN (SELECT value FROM json_each(r.entities)))) "
        "ORDER BY j.id",
        (close_run_id,),
    ).fetchall()
    return [_row(connection, "journals", r[0]) for r in ids]


def _discard_package(connection: sqlite3.Connection, package_id: str) -> dict[str, Any]:
    """Mark one audit package discarded; the change row, without the index."""
    connection.execute("UPDATE audit_packages SET status = 'discarded' WHERE id = ?", (package_id,))
    record = _row(connection, "audit_packages", package_id)
    del record["evidence_index"]
    return {"table": "audit_packages", "action": "update", "row": record}


def _first_day_after(period: str) -> str:
    year, month = int(period[:4]), int(period[5:])
    return f"{year + (month == 12)}-{month % 12 + 1:02d}-01"


def _locked_period(connection: sqlite3.Connection, period: str, entity: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM periods WHERE period = ? AND entity_id = ? AND status = 'locked'", (period, entity)
    ).fetchone() is not None


def _recorded_position(connection: sqlite3.Connection, version_id: str) -> list[dict[str, Any]]:
    """The ledger position a statements version was generated at, in the shape of ``gl_position``."""
    return [
        dict(zip(("entity_id", "scope", "entry_count", "max_seq"), row, strict=True))
        for row in connection.execute(
            "SELECT entity_id, scope, entry_count, max_seq FROM statements_gl_positions "
            "WHERE version_id = ? ORDER BY entity_id, scope DESC", (version_id,)
        )
    ]


def _published_on(connection: sqlite3.Connection, signoff_id: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM financial_reports WHERE signoff_id = ? AND status = 'published'", (signoff_id,)
    ).fetchone() is not None


def _unchanged_since_signoff(
    connection: sqlite3.Connection, signoff_id: str, period: str, entities: list[str]
) -> None:
    """Refuse when the ledger position of the period and all earlier periods is not the one of the sign-off (D60)."""
    recorded = [
        dict(zip(("entity_id", "scope", "entry_count", "max_seq"), row, strict=True))
        for row in connection.execute(
            "SELECT entity_id, scope, entry_count, max_seq FROM statements_signoff_gl_positions "
            "WHERE signoff_id = ? ORDER BY entity_id, scope DESC", (signoff_id,)
        )
    ]
    if recorded != gl_position(connection, period, entities):
        raise IntegrityRejected("state", "the ledger changed since the statements were signed off")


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


def _entry_no(connection: sqlite3.Connection, base: str) -> str:
    """``base``, or ``base-2``, ``base-3``, ... when the ledger holds it already: a reversal that the batch
    compensation returned to parked is posted again under its own entry number (XAIOS-256)."""
    entry_no, number = base, 1
    while connection.execute("SELECT 1 FROM gl_entries WHERE entry_no = ?", (entry_no,)).fetchone() is not None:
        number += 1
        entry_no = f"{base}-{number}"
    return entry_no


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
        """Post the whole batch of the run (:func:`_parked`) in one transaction: all of it, unchanged since the
        report, or none."""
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
                changes += _ledger(connection, _entry_no(connection, journal["id"]), case_id, journal)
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
        """Compensation of ``post_journal_batch``: mirrored ledger entries; the journals become reversed.

        A reversal of an adjusting journal returns to parked instead (XAIOS-256): only the accrual creates it, so it
        cannot be parked again. It keeps ``batch_id`` until it is posted again, so that compensating the same batch a
        second time before that changes nothing.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("batch_id", batch_id)
            rows = connection.execute(
                "SELECT id, status FROM journals WHERE batch_id = ? ORDER BY id", (batch_id,)
            ).fetchall()
            if not rows:
                raise IntegrityRejected("reference", f"journal batch {batch_id!r} does not exist")
            changes: list[dict[str, Any]] = []
            for journal_id, status in rows:
                if status != "posted":  # compensated already: reversed, or a reversal that is parked again
                    continue
                journal = _row(connection, "journals", journal_id)
                if connection.execute(
                    "SELECT 1 FROM periods WHERE period = ? AND entity_id = ? AND status = 'locked'",
                    (journal["period"], journal["entity_id"]),
                ).fetchone():
                    raise IntegrityRejected("state", f"period {journal['period']} of the batch is locked")
                entry_no = _entry_no(connection, f"REV-{journal_id}")
                changes += _ledger(connection, entry_no, journal["case_id"], journal, reverse=True)
                after = "parked" if journal["reverses_journal_id"] else "reversed"
                connection.execute("UPDATE journals SET status = ? WHERE id = ?", (after, journal_id))
                changes.append({"table": "journals", "action": "update", "row": _row(connection, "journals", journal_id)})
            return {"document_type": "journal_batch", "document_id": batch_id, "changes": changes}

        return execute(
            "reverse_journal_batch", idempotency_key, {"batch_id": batch_id}, apply, preview=preview, faults=self._faults
        )

    # --- XAIOS-205: account reconciliation and adjusting journals --------------------------------------------------

    def record_reconciliation_certificate(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        entity_id: str,
        account_id: str,
        reconciling_item_ids: list[str],
        gl_balance_twd: Any,
        supporting_balance_twd: Any,
        reconciling_items_twd: Any,
        unexplained_difference_twd: Any,
        oldest_item_days: int,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the reconciliation of one account and entity; the balances are the gateway's derived facts."""
        amounts = {
            "gl_balance_twd": str(gl_balance_twd),
            "supporting_balance_twd": str(supporting_balance_twd),
            "reconciling_items_twd": str(reconciling_items_twd),
            "unexplained_difference_twd": str(unexplained_difference_twd),
        }
        request = {
            "case_id": case_id, "close_run_id": close_run_id, "entity_id": entity_id, "account_id": account_id,
            "reconciling_item_ids": reconciling_item_ids, "oldest_item_days": oldest_item_days, **amounts,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if entity_id not in entities:
                raise IntegrityRejected("reference", f"entity {entity_id!r} is not in the close run")
            _closing(connection, period, entity_id, close_run_id)
            account = connection.execute(
                "SELECT is_active FROM gl_accounts WHERE id = ?", (_text("account_id", account_id),)
            ).fetchone()
            if account is None or account[0] != 1:
                raise IntegrityRejected("reference", f"account {account_id!r} is not active")
            if not isinstance(reconciling_item_ids, list) or len(set(reconciling_item_ids)) != len(reconciling_item_ids):
                raise IntegrityRejected("input", "reconciling items must be a list without repetitions")
            total = Decimal(0)
            for item_id in reconciling_item_ids:
                item = connection.execute(
                    "SELECT amount_twd FROM open_items WHERE id = ? AND account_id = ? AND entity_id = ?",
                    (_text("reconciling_item_id", item_id), account_id, entity_id),
                ).fetchone()
                if item is None:
                    raise IntegrityRejected("reference", f"{item_id!r} is not an open item of {account_id} and {entity_id}")
                total += Decimal(str(item[0]))
            values = {name: Decimal(text) for name, text in amounts.items()}
            difference = values["gl_balance_twd"] - values["supporting_balance_twd"] - total
            if values["reconciling_items_twd"] != total or values["unexplained_difference_twd"] != difference:
                raise IntegrityRejected("balance", "the balances of the certificate do not add up")
            certificate_id = PREVIEW_ID if preview else f"RC-{new_ulid()}"
            connection.execute(
                "INSERT INTO reconciliation_certificates (id, case_id, close_run_id, entity_id, account_id, "
                "gl_balance_twd, supporting_balance_twd, reconciling_items, reconciling_items_twd, "
                "unexplained_difference_twd, oldest_item_days, status, certified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (certificate_id, case_id, close_run_id, entity_id, account_id, float(values["gl_balance_twd"]),
                 float(values["supporting_balance_twd"]), json.dumps(reconciling_item_ids), float(total),
                 float(difference), oldest_item_days, _erp_now(connection)),
            )
            record = _row(connection, "reconciliation_certificates", certificate_id)
            return {
                "document_type": "reconciliation_certificate",
                "document_id": certificate_id,
                "changes": [{"table": "reconciliation_certificates", "action": "insert", "row": record}],
            }

        return execute(
            "record_reconciliation_certificate", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def post_adjusting_journal(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        entity_id: str,
        adjustment_type: str,
        basis_document_id: str,
        amount_twd: Any,
        auto_reversal_date: str,
        debit_account: str,
        credit_account: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Post an adjusting journal and park its reversal on the first day of the next period, both or neither.

        The accounts and the amount come from the gateway; control accounts, unbalanced lines and inactive accounts
        are refused here too.
        """
        request = {
            "case_id": case_id, "close_run_id": close_run_id, "entity_id": entity_id,
            "adjustment_type": adjustment_type, "basis_document_id": basis_document_id, "amount_twd": str(amount_twd),
            "auto_reversal_date": auto_reversal_date, "debit_account": debit_account, "credit_account": credit_account,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if entity_id not in entities:
                raise IntegrityRejected("reference", f"entity {entity_id!r} is not in the close run")
            _closing(connection, period, entity_id, close_run_id)
            basis = connection.execute(
                "SELECT amount_twd FROM calculation_bases WHERE id = ? AND basis_type = ? AND period = ? AND entity_id = ?",
                (_text("basis_document_id", basis_document_id), _text("adjustment_type", adjustment_type), period,
                 entity_id),
            ).fetchone()
            if basis is None:
                raise IntegrityRejected("reference", f"{basis_document_id!r} is not the calculation basis of the adjustment")
            amount = Decimal(str(basis[0]))
            if amount <= 0 or Decimal(str(amount_twd)) != amount:
                raise IntegrityRejected("state", "the journal amount differs from the calculation basis")
            if debit_account == credit_account:
                raise IntegrityRejected("input", "debit and credit account are the same")
            for account_id in (debit_account, credit_account):
                account = connection.execute(
                    "SELECT control_for, is_active FROM gl_accounts WHERE id = ?", (_text("account_id", account_id),)
                ).fetchone()
                if account is None or account[1] != 1:
                    raise IntegrityRejected("reference", f"account {account_id!r} is not active")
                if account[0] is not None:
                    raise IntegrityRejected("state", f"account {account_id!r} controls a subledger")
            reversal_date = _first_day_after(period)
            if auto_reversal_date != reversal_date:
                raise IntegrityRejected("input", f"the reversal date must be {reversal_date}")
            if connection.execute(
                "SELECT 1 FROM journals WHERE adjustment_type = ? AND basis_document_id = ? AND entity_id = ? "
                "AND period = ? AND status IN ('parked', 'posted')",
                (adjustment_type, basis_document_id, entity_id, period),
            ).fetchone():
                raise IntegrityRejected("state", f"an adjusting journal of {basis_document_id} exists for {period}")

            journal_id = PREVIEW_ID if preview else f"JV-{new_ulid()}"
            reversal_id = f"{PREVIEW_ID}-R" if preview else f"JV-{new_ulid()}"
            lines = [
                {"account_id": debit_account, "debit": float(amount), "credit": 0.0},
                {"account_id": credit_account, "debit": 0.0, "credit": float(amount)},
            ]
            mirrored = [{**line, "debit": line["credit"], "credit": line["debit"]} for line in lines]
            insert = (
                "INSERT INTO journals (id, case_id, close_run_id, entity_id, period, lines, amount_twd, status, "
                "basis_document_id, adjustment_type, auto_reversal_date, reverses_journal_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            connection.execute(insert, (
                journal_id, case_id, close_run_id, entity_id, period, json.dumps(lines), float(amount), "posted",
                basis_document_id, adjustment_type, reversal_date, None))
            connection.execute(insert, (
                reversal_id, case_id, close_run_id, entity_id, reversal_date[:7], json.dumps(mirrored), float(amount),
                "parked", basis_document_id, None, None, journal_id))
            journal = _row(connection, "journals", journal_id)
            _check_journal(connection, journal)
            changes = _ledger(connection, journal_id, case_id, journal)
            for created in (journal_id, reversal_id):
                changes.append({"table": "journals", "action": "insert", "row": _row(connection, "journals", created)})
            return {"document_type": "journal", "document_id": journal_id, "changes": changes}

        return execute("post_adjusting_journal", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def revoke_reconciliation_certificate(
        self, idempotency_key: str, *, certificate_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``record_reconciliation_certificate``: marked revoked (a revoked one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("certificate_id", certificate_id)
            row = connection.execute(
                "SELECT status FROM reconciliation_certificates WHERE id = ?", (certificate_id,)
            ).fetchone()
            result = {"document_type": "reconciliation_certificate", "document_id": certificate_id}
            if row is None:
                raise IntegrityRejected("reference", f"reconciliation certificate {certificate_id!r} does not exist")
            if row[0] == "revoked":
                return {**result, "changes": []}
            connection.execute("UPDATE reconciliation_certificates SET status = 'revoked' WHERE id = ?", (certificate_id,))
            record = _row(connection, "reconciliation_certificates", certificate_id)
            return {**result, "changes": [{"table": "reconciliation_certificates", "action": "update", "row": record}]}

        return execute(
            "revoke_reconciliation_certificate", idempotency_key, {"certificate_id": certificate_id}, apply,
            preview=preview, faults=self._faults,
        )

    def reverse_adjusting_journal(
        self, idempotency_key: str, *, journal_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``post_adjusting_journal``: mirrored ledger entries, the journal becomes reversed and its
        parked reversal is removed. Refused when the period is locked or the reversal is posted (a person decides);
        a reversed journal is a no-op."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("journal_id", journal_id)
            if connection.execute(
                "SELECT 1 FROM journals WHERE id = ? AND adjustment_type IS NOT NULL", (journal_id,)
            ).fetchone() is None:
                raise IntegrityRejected("reference", f"adjusting journal {journal_id!r} does not exist")
            journal = _row(connection, "journals", journal_id)
            result = {"document_type": "journal", "document_id": journal_id}
            if journal["status"] == "reversed":
                return {**result, "changes": []}
            if _locked_period(connection, journal["period"], journal["entity_id"]):
                raise IntegrityRejected("state", f"period {journal['period']} of the journal is locked")
            reversals = connection.execute(
                "SELECT id, status FROM journals WHERE reverses_journal_id = ?", (journal_id,)
            ).fetchall()
            if any(status == "posted" for _, status in reversals):
                raise IntegrityRejected("state", f"the reversal of {journal_id!r} is posted already")
            changes = _ledger(connection, f"REV-{journal_id}", journal["case_id"], journal, reverse=True)
            connection.execute("UPDATE journals SET status = 'reversed' WHERE id = ?", (journal_id,))
            changes.append({"table": "journals", "action": "update", "row": _row(connection, "journals", journal_id)})
            for reversal_id, status in reversals:
                if status == "parked":
                    record = _row(connection, "journals", reversal_id)
                    connection.execute("DELETE FROM journals WHERE id = ?", (reversal_id,))
                    changes.append({"table": "journals", "action": "delete", "row": record})
            return {**result, "changes": changes}

        return execute(
            "reverse_adjusting_journal", idempotency_key, {"journal_id": journal_id}, apply,
            preview=preview, faults=self._faults,
        )

    # --- XAIOS-228: financial statements --------------------------------------------------------------------------

    def generate_financial_statements(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        comparison_period: str | None,
        variance_explanations: list[dict[str, Any]] | None,
        content_hash: str,
        thresholds: tuple[Decimal, Decimal] | None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Generate one statements version of the run's period and entity, with the ledger position it was read at.

        The statements are computed here from the ledger. ``content_hash`` is the gateway's derived fact: the write
        is refused when the content computed now is not the content the gateway checked. An account with entries
        that has no mapping is refused. ``thresholds`` (tenant variance rule) is needed only with a comparison; it
        is not part of the idempotent request, because ``content_hash`` already covers what it decides.
        """
        request = {
            "case_id": case_id, "close_run_id": close_run_id, "comparison_period": comparison_period,
            "variance_explanations": variance_explanations, "content_hash": content_hash,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if len(entities) != 1:
                raise IntegrityRejected("state", "statements are generated for a close run of exactly one entity")
            entity = entities[0]
            if comparison_period is not None and (
                not isinstance(comparison_period, str) or not _PERIOD.match(comparison_period) or thresholds is None
            ):
                raise IntegrityRejected("input", "a comparison needs a period like 2026-09 and the variance thresholds")
            content, unmapped = calculate_statements(
                lambda upto: _trial_lines(connection, entity, upto), account_mapping(connection),
                entity_id=entity, period=period, comparison_period=comparison_period,
                variance_explanations=variance_explanations, thresholds=thresholds,
            )
            if unmapped:
                raise IntegrityRejected("reference", f"accounts without a statement line: {', '.join(unmapped)}")
            if statements_content_hash(content) != content_hash:
                raise IntegrityRejected("state", "the statements differ from the content the gateway checked")
            version_id = PREVIEW_ID if preview else f"FS-{new_ulid()}"
            refs = [{"ref": f"{version_id}:{key}", "key": key, "value": value}
                    for key, value in statement_references(content)]
            connection.execute(
                "INSERT INTO statements_versions (id, case_id, close_run_id, period, entity_id, comparison_period, "
                "statements, refs, tie_outs, material_variances, variance_explanations, content_hash, status, "
                "generated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (version_id, case_id, close_run_id, period, entity, comparison_period,
                 json.dumps(content["statements"]), json.dumps(refs), json.dumps(content["tie_outs"]),
                 json.dumps(content["material_variances"]),
                 json.dumps(content["variance_explanations"], ensure_ascii=False), content_hash, _erp_now(connection)),
            )
            changes = [{"table": "statements_versions", "action": "insert",
                        "row": _row(connection, "statements_versions", version_id)}]
            for position in gl_position(connection, period, entities):
                record = {"version_id": version_id, **position}
                connection.execute(
                    "INSERT INTO statements_gl_positions (version_id, entity_id, scope, entry_count, max_seq) "
                    "VALUES (:version_id, :entity_id, :scope, :entry_count, :max_seq)",
                    record,
                )
                changes.append({"table": "statements_gl_positions", "action": "insert", "row": record})
            return {"document_type": "statements_version", "document_id": version_id, "changes": changes}

        return execute(
            "generate_financial_statements", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def discard_statements_version(
        self, idempotency_key: str, *, version_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``generate_financial_statements``: marked discarded (a discarded one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("version_id", version_id)
            row = connection.execute("SELECT status FROM statements_versions WHERE id = ?", (version_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"statements version {version_id!r} does not exist")
            result = {"document_type": "statements_version", "document_id": version_id}
            if row[0] == "discarded":
                return {**result, "changes": []}
            connection.execute("UPDATE statements_versions SET status = 'discarded' WHERE id = ?", (version_id,))
            record = _row(connection, "statements_versions", version_id)
            return {**result, "changes": [{"table": "statements_versions", "action": "update", "row": record}]}

        return execute(
            "discard_statements_version", idempotency_key, {"version_id": version_id}, apply,
            preview=preview, faults=self._faults,
        )

    # --- XAIOS-222: disclosure package ----------------------------------------------------------------------------

    def create_disclosure_package(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        statements_version_id: str,
        schedule_ids: list[str],
        narrative_sections: list[dict[str, str]],
        content_hash: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Prepare one disclosure package of the latest statements version of the case's active close run.

        The schedules are computed here from the books; no figure comes from the caller. ``content_hash`` is the
        gateway's derived fact: the write is refused when the content computed now is not the one the gateway
        checked, and when the ledger position is no longer the one of the statements version (D61).
        """
        request = {
            "case_id": case_id, "statements_version_id": statements_version_id, "schedule_ids": schedule_ids,
            "narrative_sections": narrative_sections, "content_hash": content_hash,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("statements_version_id", statements_version_id)
            if (not isinstance(schedule_ids, list) or len(set(schedule_ids)) != len(schedule_ids)
                    or not all(name in SCHEDULE_NAMES for name in schedule_ids)):
                raise IntegrityRejected("input", "schedule_ids must name each disclosure schedule at most once")
            if not isinstance(narrative_sections, list) or not all(
                isinstance(s, Mapping) and isinstance(s.get("title"), str) and isinstance(s.get("text"), str)
                for s in narrative_sections
            ):
                raise IntegrityRejected("input", "every narrative section needs a title and a text")
            version = connection.execute(
                "SELECT case_id, close_run_id, period, entity_id, status, rowid FROM statements_versions WHERE id = ?",
                (statements_version_id,),
            ).fetchone()
            if version is None:
                raise IntegrityRejected("reference", f"statements version {statements_version_id!r} does not exist")
            owner, close_run_id, period, entity, status, sequence = version
            if owner != case_id:
                raise IntegrityRejected("reference", "the statements version belongs to another case")
            newer = connection.execute(
                "SELECT 1 FROM statements_versions WHERE period = ? AND status = 'active' AND rowid > ?",
                (period, sequence),
            ).fetchone()
            if status != "active" or newer is not None:
                raise IntegrityRejected("state", "the statements version is not the latest active version")
            if _active_run(connection, close_run_id, case_id)[0] != period:
                raise IntegrityRejected("state", "the statements version is not of the period of its close run")
            if _recorded_position(connection, statements_version_id) != gl_position(connection, period, [entity]):
                raise IntegrityRejected("state", "the ledger changed since the statements version was generated")
            try:
                content = calculate_disclosure(connection, statements_version_id, schedule_ids, narrative_sections)
            except ToolError as exc:
                raise IntegrityRejected("reference", str(exc)) from exc
            resolved = {reference["ref"] for reference in content["references"]}
            if any(ref not in resolved for s in narrative_sections
                   for field in (s["title"], s["text"]) for ref in REFERENCE_PATTERN.findall(field)):
                raise IntegrityRejected("reference", "a reference of the narrative does not resolve")
            if disclosure_content_hash(content) != content_hash:
                raise IntegrityRejected("state", "the package differs from the content the gateway checked")
            package_id = PREVIEW_ID if preview else f"DP-{new_ulid()}"
            connection.execute(
                "INSERT INTO disclosure_packages (id, case_id, close_run_id, statements_version_id, period, "
                "entity_id, schedules, narrative_sections, refs, open_items, content_hash, status, prepared_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (package_id, case_id, close_run_id, statements_version_id, period, entity,
                 *(json.dumps(content[key], ensure_ascii=False)
                   for key in ("schedules", "narrative_sections", "references", "open_items")),
                 content_hash, _erp_now(connection)),
            )
            record = _row(connection, "disclosure_packages", package_id)
            return {"document_type": "disclosure_package", "document_id": package_id,
                    "changes": [{"table": "disclosure_packages", "action": "insert", "row": record}]}

        return execute(
            "create_disclosure_package", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def discard_disclosure_package(
        self, idempotency_key: str, *, package_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_disclosure_package``: marked discarded (a discarded one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("package_id", package_id)
            row = connection.execute("SELECT status FROM disclosure_packages WHERE id = ?", (package_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"disclosure package {package_id!r} does not exist")
            result = {"document_type": "disclosure_package", "document_id": package_id}
            if row[0] == "discarded":
                return {**result, "changes": []}
            connection.execute("UPDATE disclosure_packages SET status = 'discarded' WHERE id = ?", (package_id,))
            record = _row(connection, "disclosure_packages", package_id)
            return {**result, "changes": [{"table": "disclosure_packages", "action": "update", "row": record}]}

        return execute(
            "discard_disclosure_package", idempotency_key, {"package_id": package_id}, apply,
            preview=preview, faults=self._faults,
        )

    # --- XAIOS-207: sign-off --------------------------------------------------------------------------------------

    def record_statements_signoff(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        statements_version_id: str,
        disclosure_package_id: str,
        content_hash: str,
        thresholds: tuple[Decimal, Decimal] | None,
        signed_by: str | None = None,
        signed_role: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record a person's sign-off of the latest statements version and its latest disclosure package.

        The statements and schedules are computed again from the books here, and the ledger position is recorded in
        the same transaction, so no entry can come in between into the position but not into the figures (D60).
        ``content_hash`` is the gateway's derived fact (:func:`signed_content_hash`). A real write without a human
        approver is refused; a preview happens before anybody approved, so it records none. ``thresholds`` is needed
        only for a version with a comparison and, as in ``generate_financial_statements``, is not part of the request.
        """
        request = {
            "case_id": case_id, "statements_version_id": statements_version_id,
            "disclosure_package_id": disclosure_package_id, "content_hash": content_hash,
            "signed_by": signed_by, "signed_role": signed_role,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("statements_version_id", statements_version_id)
            _text("disclosure_package_id", disclosure_package_id)
            if not preview:
                _text("signed_role", signed_role)
                if not _text("signed_by", signed_by).startswith("human:"):
                    raise IntegrityRejected("state", "statements are signed off by a human only")
            version = connection.execute(
                "SELECT case_id, close_run_id, period, entity_id, status, rowid, comparison_period, "
                "variance_explanations, content_hash FROM statements_versions WHERE id = ?", (statements_version_id,)
            ).fetchone()
            package = connection.execute(
                "SELECT statements_version_id, status, rowid, schedules, narrative_sections, content_hash "
                "FROM disclosure_packages WHERE id = ?", (disclosure_package_id,)
            ).fetchone()
            if version is None or package is None or package[0] != statements_version_id:
                raise IntegrityRejected("reference", "no such statements version and disclosure package of it")
            owner, close_run_id, period, entity, status, sequence = version[:6]
            if owner != case_id:
                raise IntegrityRejected("reference", "the statements version belongs to another case")
            run_period, entities = _active_run(connection, close_run_id, case_id)
            if run_period != period or entities != [entity]:
                raise IntegrityRejected("state", "the statements version is not of the period and entity of its run")
            newer = connection.execute(
                "SELECT 1 FROM statements_versions WHERE period = ? AND status = 'active' AND rowid > ?",
                (period, sequence),
            ).fetchone()
            if status != "active" or newer is not None:
                raise IntegrityRejected("state", "the statements version is not the latest active version")
            newer = connection.execute(
                "SELECT 1 FROM disclosure_packages WHERE statements_version_id = ? AND status = 'active' "
                "AND rowid > ?", (statements_version_id, package[2]),
            ).fetchone()
            if package[1] != "active" or newer is not None:
                raise IntegrityRejected("state", "the disclosure package is not the latest active package")
            position = gl_position(connection, period, entities)
            if _recorded_position(connection, statements_version_id) != position:
                raise IntegrityRejected("state", "the ledger changed since the statements version was generated")
            comparison = version[6]
            if comparison is not None and thresholds is None:
                raise IntegrityRejected("input", "a version with a comparison needs the variance thresholds")
            content, unmapped = calculate_statements(
                lambda upto: _trial_lines(connection, entity, upto), account_mapping(connection),
                entity_id=entity, period=period, comparison_period=comparison,
                variance_explanations=json.loads(version[7]), thresholds=thresholds,
            )
            if unmapped or statements_content_hash(content) != version[8]:
                raise IntegrityRejected("state", "the statements differ from what the books give now")
            try:
                schedules = [schedule["schedule"] for schedule in json.loads(package[3])]
                disclosure = calculate_disclosure(
                    connection, statements_version_id, schedules, json.loads(package[4]))
                if disclosure_content_hash(disclosure) != package[5]:
                    raise IntegrityRejected("state", "the disclosure differs from what the books give now")
                signed = signed_content_hash(connection, statements_version_id, disclosure_package_id)
            except ToolError as exc:
                raise IntegrityRejected("reference", str(exc)) from exc
            if signed != content_hash:
                raise IntegrityRejected("state", "the signed content differs from the content the gateway checked")
            if connection.execute(
                "SELECT 1 FROM statements_signoffs WHERE close_run_id = ? AND status = 'active'", (close_run_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("duplicate", "the close run already has an active sign-off")
            signoff_id = PREVIEW_ID if preview else f"SO-{new_ulid()}"
            connection.execute(
                "INSERT INTO statements_signoffs (id, case_id, close_run_id, statements_version_id, "
                "disclosure_package_id, period, entity_id, content_hash, signed_by, signed_role, signed_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                (signoff_id, case_id, close_run_id, statements_version_id, disclosure_package_id, period, entity,
                 content_hash, signed_by, signed_role, _erp_now(connection)),
            )
            changes = [{"table": "statements_signoffs", "action": "insert",
                        "row": _row(connection, "statements_signoffs", signoff_id)}]
            for row in position:
                record = {"signoff_id": signoff_id, **row}
                connection.execute(
                    "INSERT INTO statements_signoff_gl_positions (signoff_id, entity_id, scope, entry_count, max_seq) "
                    "VALUES (:signoff_id, :entity_id, :scope, :entry_count, :max_seq)",
                    record,
                )
                changes.append({"table": "statements_signoff_gl_positions", "action": "insert", "row": record})
            return {"document_type": "statements_signoff", "document_id": signoff_id, "changes": changes}

        return execute(
            "record_statements_signoff", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def revoke_statements_signoff(
        self, idempotency_key: str, *, signoff_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``record_statements_signoff``: marked revoked (a revoked one is a no-op).

        The active audit packages that rest on it are discarded in the same transaction (XAIOS-253).
        A sign-off that a published report rests on is not revoked (XAIOS-223).
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("signoff_id", signoff_id)
            row = connection.execute("SELECT status FROM statements_signoffs WHERE id = ?", (signoff_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"sign-off {signoff_id!r} does not exist")
            result = {"document_type": "statements_signoff", "document_id": signoff_id}
            if row[0] == "revoked":
                return {**result, "changes": []}
            if _published_on(connection, signoff_id):
                raise IntegrityRejected("state", f"a published report rests on sign-off {signoff_id!r}")
            connection.execute("UPDATE statements_signoffs SET status = 'revoked' WHERE id = ?", (signoff_id,))
            record = _row(connection, "statements_signoffs", signoff_id)
            changes = [{"table": "statements_signoffs", "action": "update", "row": record}]
            packages = connection.execute(
                "SELECT id FROM audit_packages WHERE signoff_id = ? AND status = 'active' ORDER BY id", (signoff_id,)
            ).fetchall()
            for (package_id,) in packages:
                changes.append(_discard_package(connection, package_id))
            return {**result, "changes": changes}

        return execute(
            "revoke_statements_signoff", idempotency_key, {"signoff_id": signoff_id}, apply,
            preview=preview, faults=self._faults,
        )

    # --- XAIOS-253: audit evidence package ------------------------------------------------------------------------

    def create_audit_package(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        close_run_id: str,
        index_hash: str,
        evidence_index: Mapping[str, Any] | None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the audit package of a close run: the index the gateway composed.

        In the same transaction the index must hash to ``index_hash``, its sign-off must be an active one of this case
        and run, and its journals must be exactly the posted journals of the period and entities, unchanged.
        ``evidence_index`` is not part of the idempotent request, because ``index_hash`` already covers it. The change
        rows carry a summary instead of the index: a preview of this write is shown to the agent and the approver.
        """
        request = {"case_id": case_id, "close_run_id": close_run_id, "index_hash": index_hash}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            if not isinstance(evidence_index, Mapping):
                raise IntegrityRejected("input", "there is no evidence index")
            text = canonical_json(dict(evidence_index))
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != index_hash:
                raise IntegrityRejected("state", "the index differs from the index the gateway checked")
            index = json.loads(text)
            if (index["case_id"], index["close_run_id"], index["period"], index["entities"]) != (
                case_id, close_run_id, period, sorted(entities)
            ):
                raise IntegrityRejected("reference", "the index is not of this case and close run")
            signoff_id = index["signoff"]["id"]
            if connection.execute(
                "SELECT 1 FROM statements_signoffs WHERE id = ? AND case_id = ? AND close_run_id = ? "
                "AND status = 'active'", (signoff_id, case_id, close_run_id)
            ).fetchone() is None:
                raise IntegrityRejected("state", f"sign-off {signoff_id!r} is not an active sign-off of this close run")
            marks = ", ".join("?" for _ in entities)
            posted = connection.execute(
                f"SELECT id FROM journals WHERE period = ? AND status = 'posted' AND entity_id IN ({marks})",
                (period, *entities),
            ).fetchall()
            books = {r[0]: journal_content_hash(_row(connection, "journals", r[0])) for r in posted}
            if books != {j["id"]: j["content_hash"] for j in index["journals"]}:
                raise IntegrityRejected("state", "the index does not hold exactly the posted journals of the period")
            if connection.execute(
                "SELECT 1 FROM audit_packages WHERE close_run_id = ? AND status = 'active'", (close_run_id,)
            ).fetchone():
                raise IntegrityRejected("state", f"close run {close_run_id!r} has an active audit package already")
            package_id = PREVIEW_ID if preview else f"AP-{new_ulid()}"
            connection.execute(
                "INSERT INTO audit_packages (id, case_id, close_run_id, period, entities, signoff_id, evidence_index, "
                "index_hash, status, assembled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (package_id, case_id, close_run_id, period, json.dumps(index["entities"]), signoff_id, text,
                 index_hash, _erp_now(connection)),
            )
            row = _row(connection, "audit_packages", package_id)
            del row["evidence_index"]
            row["summary"] = {
                "evidence_completeness_pct": index["evidence_completeness_pct"],
                "incomplete_steps": [
                    {"step_id": s["step_id"], "reasons": s["reasons"]} for s in index["steps"] if not s["complete"]
                ],
                "journals": len(index["journals"]),
                "reconciliations": len(index["reconciliations"]),
                "approvals": len(index["approvals"]),
            }
            return {
                "document_type": "audit_package",
                "document_id": package_id,
                "changes": [{"table": "audit_packages", "action": "insert", "row": row}],
            }

        return execute("create_audit_package", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def discard_audit_package(self, idempotency_key: str, *, package_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``create_audit_package``: the row stays, marked discarded (a discarded one is a no-op)."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("package_id", package_id)
            row = connection.execute("SELECT status FROM audit_packages WHERE id = ?", (package_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"audit package {package_id!r} does not exist")
            result = {"document_type": "audit_package", "document_id": package_id}
            if row[0] == "discarded":
                return {**result, "changes": []}
            if connection.execute(
                "SELECT 1 FROM financial_reports WHERE audit_package_id = ? AND status = 'published'", (package_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"a published report rests on audit package {package_id!r}")
            return {**result, "changes": [_discard_package(connection, package_id)]}

        return execute(
            "discard_audit_package", idempotency_key, {"package_id": package_id}, apply,
            preview=preview, faults=self._faults,
        )

    # --- XAIOS-223: publication and period lock -------------------------------------------------------------------

    def publish_financial_report(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        signoff_id: str,
        audit_package_id: str,
        audience: str,
        content_hash: str,
        audiences: list[str] | None,
        authorized_by: str | None = None,
        authorized_role: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the published report of a signed-off close; nothing leaves the ERP and nothing undoes it.

        In the same transaction the sign-off must be an active one of this case and close run, the hash computed again
        from the stored content must be the signed one, the ledger position must be the one of the sign-off, and the
        audit package must be an active, unchanged one of this sign-off whose evidence completeness is 100. The audience
        must be one of ``audiences``, the tenant report audiences as the ERP interface read them (never the payload;
        ``None`` when they cannot be read, which refuses); like ``thresholds`` of the sign-off they are not part of the
        request. A second report for the period and an entity is refused by the key of ``financial_report_entities``.
        A real write without a human authorizer is refused.
        """
        request = {
            "case_id": case_id, "signoff_id": signoff_id, "audit_package_id": audit_package_id, "audience": audience,
            "content_hash": content_hash, "authorized_by": authorized_by, "authorized_role": authorized_role,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("signoff_id", signoff_id)
            _text("audit_package_id", audit_package_id)
            _text("audience", audience)
            if audiences is None or audience not in audiences:
                raise IntegrityRejected("state", "the audience is not one of the tenant report audiences")
            if not preview:
                _text("authorized_role", authorized_role)
                if not _text("authorized_by", authorized_by).startswith("human:"):
                    raise IntegrityRejected("state", "a financial report is published on a human's authority only")
            signoff = connection.execute(
                "SELECT case_id, close_run_id, period, entity_id, status, statements_version_id, "
                "disclosure_package_id, content_hash FROM statements_signoffs WHERE id = ?", (signoff_id,)
            ).fetchone()
            if signoff is None:
                raise IntegrityRejected("reference", f"sign-off {signoff_id!r} does not exist")
            owner, close_run_id, period, entity, status, version_id, package_id, signed_hash = signoff
            if owner != case_id:
                raise IntegrityRejected("reference", "the sign-off belongs to another case")
            run_period, entities = _active_run(connection, close_run_id, case_id)
            if status != "active" or run_period != period or entities != [entity]:
                raise IntegrityRejected("state", "the sign-off is not an active sign-off of this close run")
            try:
                current = signed_content_hash(connection, version_id, package_id)
            except ToolError as exc:
                raise IntegrityRejected("reference", str(exc)) from exc
            if current != signed_hash or content_hash != signed_hash:
                raise IntegrityRejected("state", "the content to publish is not the signed-off content")
            _unchanged_since_signoff(connection, signoff_id, period, entities)
            audit = connection.execute(
                "SELECT evidence_index, index_hash FROM audit_packages WHERE id = ? AND case_id = ? "
                "AND close_run_id = ? AND signoff_id = ? AND status = 'active'",
                (audit_package_id, case_id, close_run_id, signoff_id),
            ).fetchone()
            if audit is None or hashlib.sha256(audit[0].encode("utf-8")).hexdigest() != audit[1]:
                raise IntegrityRejected("state", "there is no active, unchanged audit package of this sign-off")
            try:
                complete = Decimal(str(json.loads(audit[0]).get("evidence_completeness_pct"))) == 100
            except InvalidOperation:
                complete = False
            if not complete:
                raise IntegrityRejected("state", "the evidence completeness of the audit package is not 100")
            report_id = PREVIEW_ID if preview else f"FR-{new_ulid()}"
            connection.execute(
                "INSERT INTO financial_reports (id, case_id, close_run_id, period, entities, signoff_id, "
                "statements_version_id, disclosure_package_id, audit_package_id, content_hash, audience, status, "
                "authorized_by, authorized_role, published_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?, ?, ?)",
                (report_id, case_id, close_run_id, period, json.dumps(entities), signoff_id, version_id, package_id,
                 audit_package_id, signed_hash, audience, authorized_by, authorized_role, _erp_now(connection)),
            )
            changes = [{"table": "financial_reports", "action": "insert",
                        "row": _row(connection, "financial_reports", report_id)}]
            for covered in entities:
                record = {"period": period, "entity_id": covered, "report_id": report_id}
                connection.execute(
                    "INSERT INTO financial_report_entities (period, entity_id, report_id) "
                    "VALUES (:period, :entity_id, :report_id)",
                    record,
                )
                changes.append({"table": "financial_report_entities", "action": "insert", "row": record})
            return {"document_type": "financial_report", "document_id": report_id, "changes": changes}

        return execute(
            "publish_financial_report", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def lock_period(
        self, idempotency_key: str, *, case_id: str, close_run_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Lock the period of every entity of the close run and complete the run.

        In the same transaction a published report must rest on the run's active sign-off, and the ledger position
        must still be the one of that sign-off.
        """
        request = {"case_id": case_id, "close_run_id": close_run_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            period, entities = _active_run(connection, close_run_id, case_id)
            signoff = connection.execute(
                "SELECT id FROM statements_signoffs WHERE close_run_id = ? AND case_id = ? AND status = 'active'",
                (close_run_id, case_id),
            ).fetchone()
            if signoff is None or not _published_on(connection, signoff[0]):
                raise IntegrityRejected("state", "no published report rests on an active sign-off of this close run")
            _unchanged_since_signoff(connection, signoff[0], period, entities)
            locked_at = _erp_now(connection)
            changes = []
            for entity in entities:
                _closing(connection, period, entity, close_run_id)
                connection.execute(
                    "UPDATE periods SET status = 'locked', locked_at = ? WHERE period = ? AND entity_id = ?",
                    (locked_at, period, entity),
                )
                changes.append({"table": "periods", "action": "update", "row": {
                    "period": period, "entity_id": entity, "status": "locked", "close_run_id": close_run_id,
                    "locked_at": locked_at}})
            connection.execute("UPDATE close_runs SET status = 'completed' WHERE id = ?", (close_run_id,))
            changes.append({"table": "close_runs", "action": "update",
                            "row": _row(connection, "close_runs", close_run_id)})
            return {"document_type": "close_run", "document_id": close_run_id, "changes": changes}

        return execute("lock_period", idempotency_key, request, apply, preview=preview, faults=self._faults)
