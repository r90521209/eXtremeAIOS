"""Mock ERP write operations of Procure-to-Pay. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` of config/processes/p2p/actions.yaml. So far:
:meth:`P2pErpWriter.create_purchase_requisition` (``purchase_requisition.create``),
:meth:`P2pErpWriter.create_budget_commitment` (``budget.commit``; it raises the committed amount of the cost center),
and (XAIOS-181) :meth:`P2pErpWriter.create_sourcing_event` (``sourcing.shortlist``), :meth:`P2pErpWriter.issue_rfq`
(``rfq.issue``; the lines are copied from the requisition), :meth:`P2pErpWriter.award_quote` (``rfq.award``) and
:meth:`P2pErpWriter.outbox_send_supplier` (``supplier_message.send``; only an outbox row, nothing is sent), and
(XAIOS-249) :meth:`P2pErpWriter.create_purchase_contract` (``purchase_contract.finalize``; only the order id is
taken, the contract terms are the order's), plus (XAIOS-269) its compensation
:meth:`P2pErpWriter.cancel_purchase_contract`.
The compensations of the other writes from requisition to payables (XAIOS-233) and of the payment proposal,
authorization and reconciliation (XAIOS-246) are at the end of the class; each takes the id of the original write's
document and reads everything else from the ERP.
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
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.write_framework import (
    FaultInjector,
    IntegrityRejected,
    execute,
    parse_fault_config,
)
from aios.adapters.erp.mock.writes import (
    OPERATIONS,
    PREVIEW_ID,
    MockErpWriter,
    _check_case,
    _post_journal,
    _require_open_period,
    _text,
)
from aios.common import clock
from aios.common.ids import canonical_json, new_ulid

__all__ = ["P2P_OPERATIONS", "P2pErpWriter"]

P2P_OPERATIONS = (
    "create_purchase_requisition",
    "create_budget_commitment",
    "create_sourcing_event",
    "issue_rfq",
    "award_quote",
    "issue_purchase_order",
    "create_purchase_contract",
    "cancel_purchase_contract",
    "post_goods_receipt",
    "record_inspection_result",
    "register_supplier_invoice",
    "release_invoice_match",
    "post_supplier_invoice",
    "create_payment_proposal",
    "authorize_payment_proposal",
    "send_bank_payment",
    "close_payment_reconciliation",
    "cancel_purchase_requisition",
    "release_budget_commitment",
    "cancel_sourcing_event",
    "cancel_rfq",
    "revoke_award",
    "cancel_purchase_order",
    "reverse_goods_receipt",
    "reverse_inspection_result",
    "cancel_supplier_invoice",
    "reblock_invoice_match",
    "reverse_supplier_invoice",
    "cancel_payment_proposal",
    "revoke_payment_authorization",
    "reopen_payment_reconciliation",
)  # supplier messages use the existing operation name outbox_send


def _erp_now(connection: sqlite3.Connection) -> str:
    """The ERP time inside the write (the clock row; the system time when the tenant runs a real clock)."""
    row = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
    return str(row[0]) if row is not None else clock.now().isoformat()


def _cents(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _master_account(connection: sqlite3.Connection, supplier_id: str) -> tuple[str, str | None]:
    """The beneficiary account and its change date, read from the vendor master and nowhere else."""
    row = connection.execute(
        "SELECT bank_account, bank_account_changed_at FROM suppliers WHERE id = ?", (supplier_id,)
    ).fetchone()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise IntegrityRejected("state", f"supplier {supplier_id!r} has no bank account in the vendor master")
    return row[0], row[1]


def _row(connection: sqlite3.Connection, table: str, document_id: str) -> dict[str, Any]:
    cursor = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (document_id,))
    record = dict(zip((column[0] for column in cursor.description), cursor.fetchone(), strict=True))
    for column in ("lines", "supplier_ids", "attachment", "match_result"):
        if record.get(column) is not None:
            record[column] = json.loads(record[column])
    return record


def _of_case(connection: sqlite3.Connection, table: str, document_id: str, case_id: str) -> dict[str, Any]:
    """The document, which must exist and belong to the case that writes."""
    if connection.execute(f"SELECT 1 FROM {table} WHERE id = ?", (document_id,)).fetchone() is None:
        raise IntegrityRejected("reference", f"{document_id!r} does not exist in {table}")
    _check_case(connection, table, document_id, case_id)
    return _row(connection, table, document_id)


def _only(condition: Any, message: str) -> None:
    """A compensation runs in one state of its document only; anything else is left to a person."""
    if not condition:
        raise IntegrityRejected("state", message)


def _has(connection: sqlite3.Connection, table: str, column: str, value: str) -> bool:
    # table and column are names written in this module, never a caller's value
    return connection.execute(f"SELECT 1 FROM {table} WHERE {column} = ?", (value,)).fetchone() is not None


def _updated(connection: sqlite3.Connection, table: str, document_id: str) -> dict[str, Any]:
    return {"table": table, "action": "update", "row": _row(connection, table, document_id)}


def _deleted(connection: sqlite3.Connection, table: str, record: Mapping[str, Any]) -> dict[str, Any]:
    connection.execute(f"DELETE FROM {table} WHERE id = ?", (record["id"],))
    return {"table": table, "action": "delete", "row": dict(record)}


def _standing_lines(connection: sqlite3.Connection, reference_id: str) -> list[tuple[Any, ...]]:
    """The journal lines of ``reference_id`` that are not reversed yet, refused when their period takes no posting
    (D82); call it before the transaction's first write."""
    lines = connection.execute(
        "SELECT entry_no, period, account_id, debit, credit FROM gl_entries g WHERE reference_id = ? "
        "AND entry_no NOT LIKE 'REV-%' AND NOT EXISTS "
        "(SELECT 1 FROM gl_entries r WHERE r.entry_no = 'REV-' || g.entry_no) ORDER BY rowid",
        (reference_id,),
    ).fetchall()
    _only(lines, f"{reference_id!r} has no posting to reverse")
    for period in sorted({line[1] for line in lines}):
        _require_open_period(connection, period)
    return [tuple(line) for line in lines]


def _mirror(
    connection: sqlite3.Connection, case_id: str, reference_id: str, lines: list[tuple[Any, ...]]
) -> list[dict[str, Any]]:
    """The same lines with debit and credit swapped, to the last digit (a goods receipt is not rounded to cents),
    under ``REV-<entry_no>``; the originals stay."""
    changes = []
    for entry_no, period in dict.fromkeys((line[0], line[1]) for line in lines):
        changes += _post_journal(
            connection, f"REV-{entry_no}", case_id=case_id, period=period, reference_id=reference_id,
            lines=[(line[2], Decimal(str(line[4])), Decimal(str(line[3])))
                   for line in lines if line[:2] == (entry_no, period)],
        )
    return changes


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

    def create_sourcing_event(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        requisition_id: str,
        supplier_ids: list[str],
        single_source_justification: str | None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the shortlisted suppliers of a requisition; one sourcing event per requisition."""
        request = {
            "case_id": case_id,
            "requisition_id": requisition_id,
            "supplier_ids": supplier_ids,
            "single_source_justification": single_source_justification,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _of_case(connection, "purchase_requisitions", _text("requisition_id", requisition_id), case_id)
            if not isinstance(supplier_ids, list) or not supplier_ids or len(set(supplier_ids)) != len(supplier_ids):
                raise IntegrityRejected("input", "supplier_ids must be a non-empty array without repeats")
            for supplier_id in supplier_ids:
                if connection.execute("SELECT 1 FROM suppliers WHERE id = ?", (supplier_id,)).fetchone() is None:
                    raise IntegrityRejected("reference", f"supplier {supplier_id!r} does not exist")
            if connection.execute(
                "SELECT 1 FROM sourcing_events WHERE requisition_id = ?", (requisition_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"requisition {requisition_id!r} has a sourcing event already")
            event_id = PREVIEW_ID if preview else f"SE-{new_ulid()}"
            connection.execute(
                "INSERT INTO sourcing_events (id, case_id, requisition_id, supplier_ids, single_source_justification) "
                "VALUES (?, ?, ?, ?, ?)",
                (event_id, case_id, requisition_id, canonical_json(supplier_ids), single_source_justification),
            )
            return {
                "document_type": "sourcing_event",
                "document_id": event_id,
                "changes": [{"table": "sourcing_events", "action": "insert",
                             "row": _row(connection, "sourcing_events", event_id)}],
            }

        return execute("create_sourcing_event", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def issue_rfq(
        self, idempotency_key: str, *, case_id: str, sourcing_event_id: str, quote_deadline: str, preview: bool = False
    ) -> dict[str, Any]:
        """Create the RFQ; its lines are those of the event's requisition, never the caller's."""
        request = {"case_id": case_id, "sourcing_event_id": sourcing_event_id, "quote_deadline": quote_deadline}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("quote_deadline", quote_deadline)
            event = _of_case(connection, "sourcing_events", _text("sourcing_event_id", sourcing_event_id), case_id)
            if connection.execute(
                "SELECT 1 FROM rfqs WHERE sourcing_event_id = ?", (sourcing_event_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"sourcing event {sourcing_event_id!r} has an RFQ already")
            requisition = _row(connection, "purchase_requisitions", event["requisition_id"])
            rfq_id = PREVIEW_ID if preview else f"RFQ-{new_ulid()}"
            connection.execute(
                "INSERT INTO rfqs (id, case_id, sourcing_event_id, lines, quote_deadline, status, awarded_quote_id) "
                "VALUES (?, ?, ?, ?, ?, 'sent', NULL)",
                (rfq_id, case_id, sourcing_event_id, canonical_json(requisition["lines"]), quote_deadline),
            )
            return {
                "document_type": "rfq",
                "document_id": rfq_id,
                "changes": [{"table": "rfqs", "action": "insert", "row": _row(connection, "rfqs", rfq_id)}],
            }

        return execute("issue_rfq", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def award_quote(
        self, idempotency_key: str, *, case_id: str, rfq_id: str, quote_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Mark the RFQ awarded to one of its quotes."""
        request = {"case_id": case_id, "rfq_id": rfq_id, "quote_id": quote_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            rfq = _of_case(connection, "rfqs", _text("rfq_id", rfq_id), case_id)
            if rfq["status"] != "sent":
                raise IntegrityRejected("state", f"RFQ {rfq_id!r} is {rfq['status']!r}, not sent")
            if connection.execute(
                "SELECT 1 FROM supplier_quotes WHERE id = ? AND rfq_id = ?", (_text("quote_id", quote_id), rfq_id)
            ).fetchone() is None:
                raise IntegrityRejected("reference", f"quote {quote_id!r} is not a quote of RFQ {rfq_id!r}")
            connection.execute("UPDATE rfqs SET status = 'awarded', awarded_quote_id = ? WHERE id = ?", (quote_id, rfq_id))
            return {
                "document_type": "rfq",
                "document_id": rfq_id,
                "changes": [{"table": "rfqs", "action": "update", "row": _row(connection, "rfqs", rfq_id)}],
            }

        return execute("award_quote", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def issue_purchase_order(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        rfq_id: str,
        quote_id: str,
        delivery_site_id: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Issue the purchase order of the awarded quote.

        The supplier, the lines (RFQ quantity at the quoted unit price), the payment terms and the promised date
        are taken from the awarded quote here; the amount is computed here. The delivery address is the address
        of the registered company site ``delivery_site_id``. One open purchase order per requisition.
        """
        request = {"case_id": case_id, "rfq_id": rfq_id, "quote_id": quote_id, "delivery_site_id": delivery_site_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            rfq = _of_case(connection, "rfqs", _text("rfq_id", rfq_id), case_id)
            if rfq["status"] != "awarded" or rfq["awarded_quote_id"] != _text("quote_id", quote_id):
                raise IntegrityRejected("state", f"quote {quote_id!r} is not the awarded quote of RFQ {rfq_id!r}")
            quote = _row(connection, "supplier_quotes", quote_id)
            site = connection.execute(
                "SELECT address FROM company_sites WHERE id = ?", (_text("delivery_site_id", delivery_site_id),)
            ).fetchone()
            if site is None:
                raise IntegrityRejected("reference", f"company site {delivery_site_id!r} does not exist")
            event = _row(connection, "sourcing_events", rfq["sourcing_event_id"])
            if connection.execute(
                "SELECT 1 FROM purchase_orders WHERE requisition_id = ? AND status <> 'cancelled'",
                (event["requisition_id"],),
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"requisition {event['requisition_id']!r} has a purchase order already")
            price = {line["material_id"]: Decimal(str(line["unit_price"])) for line in quote["lines"]}
            lines, amount, open_qty = [], Decimal(0), Decimal(0)
            for line in rfq["lines"]:
                if line["material_id"] not in price:
                    raise IntegrityRejected("reference", f"the quote has no price for {line['material_id']!r}")
                lines.append({"material_id": line["material_id"], "qty": line["qty"],
                              "unit_price": float(price[line["material_id"]])})
                amount += Decimal(str(line["qty"])) * price[line["material_id"]]
                open_qty += Decimal(str(line["qty"]))
            order_id = PREVIEW_ID if preview else f"PO-{new_ulid()}"
            connection.execute(
                "INSERT INTO purchase_orders (id, case_id, requisition_id, rfq_id, quote_id, supplier_id, lines, "
                "amount_twd, payment_terms, delivery_address, promised_date, status, open_qty) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?)",
                (order_id, case_id, event["requisition_id"], rfq_id, quote_id, quote["supplier_id"],
                 canonical_json(lines), float(amount), quote["payment_terms"], site[0], quote["delivery_date"],
                 float(open_qty)),
            )
            return {
                "document_type": "purchase_order",
                "document_id": order_id,
                "changes": [{"table": "purchase_orders", "action": "insert",
                             "row": _row(connection, "purchase_orders", order_id)}],
            }

        return execute("issue_purchase_order", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def create_purchase_contract(
        self, idempotency_key: str, *, case_id: str, po_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Send the contract of a confirmed order for signature (XAIOS-249); one live contract per order."""
        request = {"case_id": case_id, "po_id": po_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            order = _of_case(connection, "purchase_orders", _text("po_id", po_id), case_id)
            if order["status"] != "confirmed":
                raise IntegrityRejected("state", f"purchase order {po_id!r} is {order['status']!r}, not confirmed")
            if connection.execute(
                "SELECT 1 FROM purchase_contracts WHERE po_id = ? AND status <> 'cancelled'", (po_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"purchase order {po_id!r} has a purchase contract already")
            contract_id = PREVIEW_ID if preview else f"PCT-{new_ulid()}"
            connection.execute(
                "INSERT INTO purchase_contracts (id, case_id, po_id, status) VALUES (?, ?, ?, 'sent_for_signature')",
                (contract_id, case_id, po_id),
            )
            return {
                "document_type": "purchase_contract",
                "document_id": contract_id,
                "changes": [{"table": "purchase_contracts", "action": "insert",
                             "row": _row(connection, "purchase_contracts", contract_id)}],
            }

        return execute(
            "create_purchase_contract", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def cancel_purchase_contract(
        self, idempotency_key: str, *, contract_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_purchase_contract`` (XAIOS-269).

        Only a contract sent for signature becomes cancelled; a signed, cancelled or missing one is refused.
        Only ``status`` changes.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("contract_id", contract_id)
            before = connection.execute(
                "SELECT status FROM purchase_contracts WHERE id = ?", (contract_id,)
            ).fetchone()
            if before is None:
                raise IntegrityRejected("reference", f"purchase contract {contract_id!r} does not exist")
            if before[0] != "sent_for_signature":
                raise IntegrityRejected(
                    "state", f"purchase contract {contract_id!r} is {before[0]!r} and cannot be cancelled"
                )
            connection.execute("UPDATE purchase_contracts SET status = 'cancelled' WHERE id = ?", (contract_id,))
            return {
                "document_type": "purchase_contract",
                "document_id": contract_id,
                "changes": [{"table": "purchase_contracts", "action": "update",
                             "row": _row(connection, "purchase_contracts", contract_id)}],
            }

        return execute(
            "cancel_purchase_contract",
            idempotency_key,
            {"contract_id": contract_id},
            apply,
            preview=preview,
            faults=self._faults,
        )

    def post_goods_receipt(
        self, idempotency_key: str, *, case_id: str, po_id: str, delivery_note_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Post the receipt of a delivery note (XAIOS-183).

        The received quantities are those of the delivery note, never the caller's. Effects: the stock in quality
        inspection of each material rises, the open quantity of the order falls, and one balanced journal is posted
        (debit 1210 raw materials, credit 2179 accrued payables for goods received, both at the order's prices).
        One receipt per delivery note.
        """
        request = {"case_id": case_id, "po_id": po_id, "delivery_note_id": delivery_note_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            order = _of_case(connection, "purchase_orders", _text("po_id", po_id), case_id)
            if connection.execute(
                "SELECT 1 FROM delivery_notes WHERE id = ? AND po_id = ?", (_text("delivery_note_id", delivery_note_id), po_id)
            ).fetchone() is None:
                raise IntegrityRejected("reference", f"{delivery_note_id!r} is not a delivery note of {po_id!r}")
            note = _row(connection, "delivery_notes", delivery_note_id)
            if connection.execute(
                "SELECT 1 FROM goods_receipts WHERE delivery_note_id = ?", (delivery_note_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"delivery note {delivery_note_id!r} has a goods receipt already")
            price = {line["material_id"]: Decimal(str(line["unit_price"])) for line in order["lines"]}
            value, received = Decimal(0), Decimal(0)
            for line in note["lines"]:
                if line["material_id"] not in price:
                    raise IntegrityRejected("reference", f"{line['material_id']!r} is not on purchase order {po_id!r}")
                value += Decimal(str(line["qty"])) * price[line["material_id"]]
                received += Decimal(str(line["qty"]))
            clock_row = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            received_at = clock_row[0] if clock_row is not None else note["delivered_at"]
            _require_open_period(connection, received_at[:7])
            receipt_id = PREVIEW_ID if preview else f"GR-{new_ulid()}"
            connection.execute(
                "INSERT INTO goods_receipts (id, case_id, po_id, delivery_note_id, lines, status, received_at) "
                "VALUES (?, ?, ?, ?, ?, 'posted', ?)",
                (receipt_id, case_id, po_id, delivery_note_id, canonical_json(note["lines"]), received_at),
            )
            for line in note["lines"]:
                connection.execute(
                    "INSERT INTO stock_p2p (id, in_inspection, unrestricted, blocked) VALUES (?, ?, 0, 0) "
                    "ON CONFLICT (id) DO UPDATE SET in_inspection = in_inspection + excluded.in_inspection",
                    (line["material_id"], float(line["qty"])),
                )
            connection.execute(
                "UPDATE purchase_orders SET open_qty = MAX(open_qty - ?, 0) WHERE id = ?", (float(received), po_id)
            )
            entry_no = PREVIEW_ID if preview else f"JE-{new_ulid()}"
            for account_id, debit, credit in (("1210", float(value), 0.0), ("2179", 0.0, float(value))):
                connection.execute(
                    "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (entry_no, case_id, received_at[:7], account_id, debit, credit, receipt_id),
                )
            changes = [{"table": "goods_receipts", "action": "insert", "row": _row(connection, "goods_receipts", receipt_id)}]
            for line in note["lines"]:
                cursor = connection.execute("SELECT * FROM stock_p2p WHERE id = ?", (line["material_id"],))
                changes.append({"table": "stock_p2p", "action": "update",
                                "row": dict(zip((c[0] for c in cursor.description), cursor.fetchone(), strict=True))})
            cursor = connection.execute(
                "SELECT entry_no, case_id, period, account_id, debit, credit, reference_id FROM gl_entries "
                "WHERE entry_no = ? ORDER BY rowid", (entry_no,)
            )
            columns = [column[0] for column in cursor.description]
            changes += [{"table": "gl_entries", "action": "insert", "row": dict(zip(columns, row, strict=True))}
                        for row in cursor.fetchall()]
            return {"document_type": "goods_receipt", "document_id": receipt_id, "changes": changes}

        return execute("post_goods_receipt", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def record_inspection_result(
        self, idempotency_key: str, *, case_id: str, receipt_id: str, inspection_report_id: str, decision: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record the decision on an inspection report (XAIOS-183).

        The quantities are those of the report, never the caller's: the accepted quantity moves from stock in
        quality inspection to unrestricted stock, the rejected quantity to blocked stock. The receipt becomes
        ``accepted`` (decision accept or accept_with_deviation) or ``rejected``. One decision per report.
        """
        request = {"case_id": case_id, "receipt_id": receipt_id, "inspection_report_id": inspection_report_id,
                   "decision": decision}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            if decision not in ("accept", "reject", "accept_with_deviation"):
                raise IntegrityRejected("input", f"decision must be accept, reject or accept_with_deviation, got {decision!r}")
            receipt = _of_case(connection, "goods_receipts", _text("receipt_id", receipt_id), case_id)
            if connection.execute(
                "SELECT 1 FROM inspection_reports WHERE id = ? AND receipt_id = ?",
                (_text("inspection_report_id", inspection_report_id), receipt_id),
            ).fetchone() is None:
                raise IntegrityRejected("reference", f"{inspection_report_id!r} is not an inspection report of {receipt_id!r}")
            report = _row(connection, "inspection_reports", inspection_report_id)
            if report["decision"] is not None or receipt["status"] != "posted":
                raise IntegrityRejected("state", f"inspection report {inspection_report_id!r} has a decision already")
            for line in report["lines"]:
                accepted, rejected = float(line["accepted_qty"]), float(line["rejected_qty"])
                connection.execute(
                    "UPDATE stock_p2p SET in_inspection = in_inspection - ?, unrestricted = unrestricted + ?, "
                    "blocked = blocked + ? WHERE id = ?",
                    (accepted + rejected, accepted, rejected, line["material_id"]),
                )
            connection.execute("UPDATE inspection_reports SET decision = ? WHERE id = ?", (decision, inspection_report_id))
            connection.execute(
                "UPDATE goods_receipts SET status = ? WHERE id = ?",
                ("rejected" if decision == "reject" else "accepted", receipt_id),
            )
            changes = [
                {"table": "inspection_reports", "action": "update", "row": _row(connection, "inspection_reports", inspection_report_id)},
                {"table": "goods_receipts", "action": "update", "row": _row(connection, "goods_receipts", receipt_id)},
            ]
            for line in report["lines"]:
                cursor = connection.execute("SELECT * FROM stock_p2p WHERE id = ?", (line["material_id"],))
                changes.append({"table": "stock_p2p", "action": "update",
                                "row": dict(zip((c[0] for c in cursor.description), cursor.fetchone(), strict=True))})
            return {"document_type": "inspection_report", "document_id": inspection_report_id, "changes": changes}

        return execute("record_inspection_result", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def register_supplier_invoice(
        self, idempotency_key: str, *, case_id: str, inbound_document_id: str, po_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Register an inbound invoice (XAIOS-184): the amounts are copied from the inbound document, never the caller's.

        The new supplier invoice is blocked for payment (``match_pending``) until :meth:`release_invoice_match`. Policy
        (supplier, tax id, bank account, duplicate, VAT) belongs to the gateway; here only integrity is checked.
        """
        request = {"case_id": case_id, "inbound_document_id": inbound_document_id, "po_id": po_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            inbound = _of_case(connection, "inbound_invoices", _text("inbound_document_id", inbound_document_id), case_id)
            if inbound["po_id"] != _text("po_id", po_id):
                raise IntegrityRejected("reference", f"{inbound_document_id!r} does not reference purchase order {po_id!r}")
            if inbound["registered"]:
                raise IntegrityRejected("state", f"inbound invoice {inbound_document_id!r} is registered already")
            invoice_id = PREVIEW_ID if preview else f"SI-{new_ulid()}"
            connection.execute(
                "INSERT INTO supplier_invoices (id, case_id, source_document_id, po_id, supplier_id, invoice_no, lines, "
                "net_twd, tax_twd, total_twd, invoice_date, payment_block, match_result, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'match_pending', NULL, 'registered')",
                (invoice_id, case_id, inbound_document_id, po_id, inbound["supplier_id"], inbound["invoice_no"],
                 canonical_json(inbound["lines"]), inbound["net_twd"], inbound["tax_twd"], inbound["gross_twd"],
                 inbound["invoice_date"]),
            )
            connection.execute("UPDATE inbound_invoices SET registered = 1 WHERE id = ?", (inbound_document_id,))
            return {
                "document_type": "supplier_invoice",
                "document_id": invoice_id,
                "changes": [
                    {"table": "supplier_invoices", "action": "insert", "row": _row(connection, "supplier_invoices", invoice_id)},
                    {"table": "inbound_invoices", "action": "update", "row": _row(connection, "inbound_invoices", inbound_document_id)},
                ],
            }

        return execute("register_supplier_invoice", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def release_invoice_match(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, match_result: Mapping[str, Any], preview: bool = False
    ) -> dict[str, Any]:
        """Release the match block of a registered invoice and store the match result (XAIOS-184).

        ``match_result`` is the gateway's derived outcome (variances, tolerance, accepted quantity); this write does not
        recompute it. The invoice must be registered and still blocked with ``match_pending``.
        """
        request = {"case_id": case_id, "invoice_id": invoice_id, "match_result": dict(match_result)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            invoice = _of_case(connection, "supplier_invoices", _text("invoice_id", invoice_id), case_id)
            if invoice["status"] != "registered" or invoice["payment_block"] != "match_pending":
                raise IntegrityRejected("state", f"invoice {invoice_id!r} is not blocked with match_pending")
            if not isinstance(match_result, Mapping) or not match_result:
                raise IntegrityRejected("input", "match_result must be a non-empty object")
            connection.execute(
                "UPDATE supplier_invoices SET payment_block = NULL, match_result = ?, status = 'matched' WHERE id = ?",
                (canonical_json(dict(match_result)), invoice_id),
            )
            return {
                "document_type": "supplier_invoice",
                "document_id": invoice_id,
                "changes": [{"table": "supplier_invoices", "action": "update",
                             "row": _row(connection, "supplier_invoices", invoice_id)}],
            }

        return execute("release_invoice_match", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def post_supplier_invoice(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, due_date: str, preview: bool = False
    ) -> dict[str, Any]:
        """Post a matched invoice to accounts payable (XAIOS-184).

        The AP open item is the invoice total; ``due_date`` is the gateway's derived fact. One balanced journal: debit
        2179 accrued payables (the net amount) and 1268 input VAT, credit 2171 accounts payable (the total). The budget
        commitment of the order's requisition is released and its cost center's spent amount rises by the net amount.
        """
        request = {"case_id": case_id, "invoice_id": invoice_id, "due_date": due_date}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("due_date", due_date)
            invoice = _of_case(connection, "supplier_invoices", _text("invoice_id", invoice_id), case_id)
            if invoice["status"] != "matched" or invoice["payment_block"] is not None:
                raise IntegrityRejected("state", f"invoice {invoice_id!r} is not matched and released")
            if connection.execute("SELECT 1 FROM ap_items WHERE invoice_id = ?", (invoice_id,)).fetchone() is not None:
                raise IntegrityRejected("state", f"invoice {invoice_id!r} has an AP item already")
            order = _row(connection, "purchase_orders", invoice["po_id"])
            commitment = connection.execute(
                "SELECT id, cost_center, amount_twd FROM budget_commitments WHERE requisition_id = ? AND status = 'committed'",
                (order["requisition_id"],),
            ).fetchone()
            if commitment is None:
                raise IntegrityRejected("state", f"purchase order {order['id']!r} has no budget commitment to release")
            commitment_id, cost_center, committed = commitment
            _require_open_period(connection, invoice["invoice_date"][:7])
            item_id = PREVIEW_ID if preview else f"AP-{new_ulid()}"
            connection.execute(
                "INSERT INTO ap_items (id, case_id, invoice_id, supplier_id, original_twd, open_twd, due_date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item_id, case_id, invoice_id, invoice["supplier_id"], invoice["total_twd"], invoice["total_twd"], due_date),
            )
            connection.execute("UPDATE supplier_invoices SET status = 'posted' WHERE id = ?", (invoice_id,))
            connection.execute("UPDATE budget_commitments SET status = 'released' WHERE id = ?", (commitment_id,))
            connection.execute(
                "UPDATE cost_centers SET committed_twd = committed_twd - ?, spent_twd = spent_twd + ? WHERE id = ?",
                (committed, invoice["net_twd"], cost_center),
            )
            entry_no = PREVIEW_ID if preview else f"JE-{new_ulid()}"
            for account_id, debit, credit in (
                ("2179", invoice["net_twd"], 0.0), ("1268", invoice["tax_twd"], 0.0), ("2171", 0.0, invoice["total_twd"]),
            ):
                connection.execute(
                    "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (entry_no, case_id, invoice["invoice_date"][:7], account_id, debit, credit, invoice_id),
                )
            cursor = connection.execute(
                "SELECT entry_no, case_id, period, account_id, debit, credit, reference_id FROM gl_entries "
                "WHERE entry_no = ? ORDER BY rowid", (entry_no,)
            )
            columns = [column[0] for column in cursor.description]
            changes = [
                {"table": "ap_items", "action": "insert", "row": _row(connection, "ap_items", item_id)},
                {"table": "supplier_invoices", "action": "update", "row": _row(connection, "supplier_invoices", invoice_id)},
                {"table": "budget_commitments", "action": "update", "row": _row(connection, "budget_commitments", commitment_id)},
                {"table": "cost_centers", "action": "update", "row": _row(connection, "cost_centers", cost_center)},
            ]
            changes += [{"table": "gl_entries", "action": "insert", "row": dict(zip(columns, row, strict=True))}
                        for row in cursor.fetchall()]
            return {"document_type": "ap_item", "document_id": item_id, "changes": changes}

        return execute("post_supplier_invoice", idempotency_key, request, apply, preview=preview, faults=self._faults)

    # --- payment and bank reconciliation (XAIOS-185) ---------------------------------------------

    def create_payment_proposal(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        ap_item_id: str,
        amount_twd: Any,
        pay_date: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Propose the payment of one open AP item.

        ``amount_twd`` and ``pay_date`` are the gateway's derived facts; the amount must be the open amount. The
        beneficiary account is read from the vendor master here. One live proposal per AP item.
        """
        request = {"case_id": case_id, "ap_item_id": ap_item_id, "amount_twd": str(amount_twd), "pay_date": pay_date}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("pay_date", pay_date)
            item = _of_case(connection, "ap_items", _text("ap_item_id", ap_item_id), case_id)
            if _cents(item["open_twd"]) <= 0 or _cents(amount_twd) != _cents(item["open_twd"]):
                raise IntegrityRejected("state", f"the proposed amount is not the open amount of {ap_item_id!r}")
            if connection.execute(
                "SELECT 1 FROM payment_proposals WHERE ap_item_id = ? AND status <> 'cancelled'", (ap_item_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"AP item {ap_item_id!r} is in a payment proposal already")
            account, changed_at = _master_account(connection, item["supplier_id"])
            proposal_id = PREVIEW_ID if preview else f"PP-{new_ulid()}"
            connection.execute(
                "INSERT INTO payment_proposals (id, case_id, ap_item_id, supplier_id, amount_twd, bank_account, "
                "bank_account_changed_at, pay_date, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'proposed')",
                (proposal_id, case_id, ap_item_id, item["supplier_id"], item["open_twd"], account, changed_at, pay_date),
            )
            return {
                "document_type": "payment_proposal",
                "document_id": proposal_id,
                "changes": [{"table": "payment_proposals", "action": "insert",
                             "row": _row(connection, "payment_proposals", proposal_id)}],
            }

        return execute("create_payment_proposal", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def authorize_payment_proposal(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        proposal_id: str,
        authorized_by: str | None = None,
        authorized_role: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Authorize a proposed payment and record the approving human.

        A real write without a human approver is refused (an ``auto_by_policy`` approval is not one). A preview
        happens before anybody approved, so it records none.
        """
        request = {"case_id": case_id, "proposal_id": proposal_id, "authorized_by": authorized_by,
                   "authorized_role": authorized_role}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            proposal = _of_case(connection, "payment_proposals", _text("proposal_id", proposal_id), case_id)
            if proposal["status"] != "proposed":
                raise IntegrityRejected("state", f"payment proposal {proposal_id!r} is not in status proposed")
            if not preview:
                _text("authorized_role", authorized_role)
                if not _text("authorized_by", authorized_by).startswith("human:"):
                    raise IntegrityRejected("state", "a payment is authorized by a human only")
            connection.execute(
                "UPDATE payment_proposals SET status = 'authorized', authorized_by = ?, authorized_role = ?, "
                "authorized_at = ? WHERE id = ?",
                (authorized_by, authorized_role, _erp_now(connection), proposal_id),
            )
            return {
                "document_type": "payment_proposal",
                "document_id": proposal_id,
                "changes": [{"table": "payment_proposals", "action": "update",
                             "row": _row(connection, "payment_proposals", proposal_id)}],
            }

        return execute(
            "authorize_payment_proposal", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def send_bank_payment(
        self, idempotency_key: str, *, case_id: str, proposal_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Send the authorized payment once. Amount and account are the proposal's; no journal until confirmed."""
        request = {"case_id": case_id, "proposal_id": proposal_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            proposal = _of_case(connection, "payment_proposals", _text("proposal_id", proposal_id), case_id)
            if proposal["status"] != "authorized":
                raise IntegrityRejected("state", f"payment proposal {proposal_id!r} is not authorized")
            if connection.execute("SELECT 1 FROM bank_payments WHERE proposal_id = ?", (proposal_id,)).fetchone():
                raise IntegrityRejected("state", f"payment proposal {proposal_id!r} has been executed already")
            account, _ = _master_account(connection, proposal["supplier_id"])
            if account != proposal["bank_account"]:
                raise IntegrityRejected("state", "the vendor master bank account changed since the proposal")
            item = _row(connection, "ap_items", proposal["ap_item_id"])
            if _cents(item["open_twd"]) != _cents(proposal["amount_twd"]):
                raise IntegrityRejected("state", "the AP item is no longer open for the authorized amount")
            payment_id = PREVIEW_ID if preview else f"BP-{new_ulid()}"
            connection.execute(
                "INSERT INTO bank_payments (id, case_id, proposal_id, amount_twd, bank_account, status, sent_at) "
                "VALUES (?, ?, ?, ?, ?, 'sent', ?)",
                (payment_id, case_id, proposal_id, proposal["amount_twd"], account, _erp_now(connection)),
            )
            connection.execute("UPDATE payment_proposals SET status = 'executed' WHERE id = ?", (proposal_id,))
            return {
                "document_type": "bank_payment",
                "document_id": payment_id,
                "changes": [
                    {"table": "bank_payments", "action": "insert", "row": _row(connection, "bank_payments", payment_id)},
                    {"table": "payment_proposals", "action": "update",
                     "row": _row(connection, "payment_proposals", proposal_id)},
                ],
            }

        return execute("send_bank_payment", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def close_payment_reconciliation(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        po_id: str,
        difference_twd: Any,
        bank_debit_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Close the payment reconciliation of one order; both figures are the gateway's derived facts."""
        request = {"case_id": case_id, "po_id": po_id, "difference_twd": str(difference_twd),
                   "bank_debit_twd": str(bank_debit_twd)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _of_case(connection, "purchase_orders", _text("po_id", po_id), case_id)
            if connection.execute("SELECT 1 FROM payment_reconciliations WHERE po_id = ?", (po_id,)).fetchone():
                raise IntegrityRejected("state", f"purchase order {po_id!r} is reconciled already")
            record_id = PREVIEW_ID if preview else f"PRC-{new_ulid()}"
            connection.execute(
                "INSERT INTO payment_reconciliations (id, case_id, po_id, status, difference_twd, bank_debit_twd, "
                "closed_at) VALUES (?, ?, ?, 'closed', ?, ?, ?)",
                (record_id, case_id, po_id, float(difference_twd), float(bank_debit_twd), _erp_now(connection)),
            )
            return {
                "document_type": "payment_reconciliation",
                "document_id": record_id,
                "changes": [{"table": "payment_reconciliations", "action": "insert",
                             "row": _row(connection, "payment_reconciliations", record_id)}],
            }

        return execute(
            "close_payment_reconciliation", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def outbox_send_supplier(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        to_supplier_id: str,
        template: str,
        variables: dict[str, Any],
        related_document_id: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record a message to the supplier's master-data contact; nothing leaves the system.

        ``related_document_id`` is an RFQ of this case that invited the supplier. With template ``rfq_request``
        the RFQ document is generated here, from the RFQ lines and the material master: no price, no budget,
        no other supplier. With template ``purchase_order`` (XAIOS-182) it is a purchase order of this case and
        the supplier, and the purchase order document is generated here from the order itself. With template
        ``remittance_advice`` (XAIOS-185) it is a confirmed bank payment of this case to this supplier.
        """
        request = {
            "case_id": case_id,
            "to_supplier_id": to_supplier_id,
            "template": template,
            "variables": variables,
            "related_document_id": related_document_id,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "to_supplier_id", "template"):
                _text(name, request[name])
            if not isinstance(variables, dict):
                raise IntegrityRejected("input", f"variables must be an object, got {variables!r}")
            row = connection.execute("SELECT contact_email FROM suppliers WHERE id = ?", (to_supplier_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"supplier {to_supplier_id!r} does not exist")
            if not isinstance(row[0], str) or not row[0].strip():
                raise IntegrityRejected("state", f"supplier {to_supplier_id!r} has no contact_email")
            rfq = None
            attachment = None
            if template == "purchase_order":
                order = _of_case(connection, "purchase_orders", _text("related_document_id", related_document_id), case_id)
                if order["supplier_id"] != to_supplier_id:
                    raise IntegrityRejected("reference", f"{order['id']!r} is not a purchase order of {to_supplier_id!r}")
                lines = []
                for line in order["lines"]:
                    name, uom = connection.execute(
                        "SELECT name, uom FROM materials WHERE id = ?", (line["material_id"],)
                    ).fetchone()
                    lines.append({"material_id": line["material_id"], "name": name, "uom": uom,
                                  "qty": line["qty"], "unit_price": line["unit_price"]})
                attachment = canonical_json({
                    "po_id": order["id"], "lines": lines, "amount_twd": order["amount_twd"],
                    "payment_terms": order["payment_terms"], "delivery_address": order["delivery_address"],
                    "promised_date": order["promised_date"],
                })
            elif template == "remittance_advice":
                payment = _of_case(connection, "bank_payments", _text("related_document_id", related_document_id), case_id)
                paid_to = _row(connection, "payment_proposals", payment["proposal_id"])["supplier_id"]
                if payment["status"] != "confirmed" or paid_to != to_supplier_id:
                    raise IntegrityRejected("reference", "a remittance advice goes to the paid supplier after confirmation")
            elif related_document_id is not None:
                rfq = _of_case(connection, "rfqs", _text("related_document_id", related_document_id), case_id)
                event = _row(connection, "sourcing_events", rfq["sourcing_event_id"])
                if to_supplier_id not in event["supplier_ids"]:
                    raise IntegrityRejected("reference", f"supplier {to_supplier_id!r} is not invited to {rfq['id']!r}")
            if template == "rfq_request":
                if rfq is None:
                    raise IntegrityRejected("input", "rfq_request needs the RFQ as related_document_id")
                lines = []
                for line in rfq["lines"]:
                    name, uom = connection.execute(
                        "SELECT name, uom FROM materials WHERE id = ?", (line["material_id"],)
                    ).fetchone()
                    lines.append({"material_id": line["material_id"], "name": name, "uom": uom, "qty": line["qty"]})
                attachment = canonical_json(
                    {"rfq_id": rfq["id"], "quote_deadline": rfq["quote_deadline"], "lines": lines}
                )
            message_id = PREVIEW_ID if preview else f"OB-{new_ulid()}"
            connection.execute(
                "INSERT INTO outbox (id, case_id, supplier_id, recipient, template, content, related_document_id, "
                "status, attachment) VALUES (?, ?, ?, ?, ?, ?, ?, 'sent', ?)",
                (message_id, case_id, to_supplier_id, row[0], template, canonical_json(variables),
                 related_document_id, attachment),
            )
            message = _row(connection, "outbox", message_id)
            del message["customer_id"]  # always empty for a supplier
            return {
                "document_type": "outbox_message",
                "document_id": message_id,
                "changes": [{"table": "outbox", "action": "insert", "row": message}],
            }

        return execute("outbox_send", idempotency_key, request, apply, preview=preview, faults=self._faults)

    # --- compensations (XAIOS-233) ---------------------------------------------------------------
    # Each runs in one state of its document only: a run interrupted before the read-back may be compensated late,
    # and later work that was legitimately finished must not be undone. A document that is already compensated (and
    # still there) succeeds without a change; a deleted one replays under its key and is not found under another.

    def _compensate(
        self,
        operation: str,
        idempotency_key: str,
        case_id: str,
        document_id: str,
        preview: bool,
        *,
        table: str,
        document_type: str,
        undo: Callable[[sqlite3.Connection, dict[str, Any]], list[dict[str, Any]]],
    ) -> dict[str, Any]:
        """One transaction: ``undo`` gets the document of the case and returns the ``changes``."""
        request = {"case_id": case_id, "document_id": document_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            record = _of_case(connection, table, _text("document_id", document_id), case_id)
            return {"document_type": document_type, "document_id": document_id, "changes": undo(connection, record)}

        return execute(operation, idempotency_key, request, apply, preview=preview, faults=self._faults)

    def cancel_purchase_requisition(
        self, idempotency_key: str, *, case_id: str, requisition_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_purchase_requisition``: open, no commitment, no sourcing event -> cancelled."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "cancelled":
                return []
            used = _has(connection, "budget_commitments", "requisition_id", requisition_id) or _has(
                connection, "sourcing_events", "requisition_id", requisition_id
            )
            _only(record["status"] == "open" and not used,
                  f"requisition {requisition_id!r} has a budget commitment or a sourcing event")
            connection.execute("UPDATE purchase_requisitions SET status = 'cancelled' WHERE id = ?", (requisition_id,))
            return [_updated(connection, "purchase_requisitions", requisition_id)]

        return self._compensate(
            "cancel_purchase_requisition", idempotency_key, case_id, requisition_id, preview,
            table="purchase_requisitions", document_type="purchase_requisition", undo=undo,
        )

    def release_budget_commitment(
        self, idempotency_key: str, *, case_id: str, commitment_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_budget_commitment``: committed and not sourced -> released, amount taken back."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            # Checked first: a posted invoice also leaves the commitment released, and that is not undone here.
            _only(not _has(connection, "sourcing_events", "requisition_id", record["requisition_id"]),
                  f"the requisition of commitment {commitment_id!r} has a sourcing event")
            if record["status"] == "released":
                return []
            connection.execute("UPDATE budget_commitments SET status = 'released' WHERE id = ?", (commitment_id,))
            connection.execute(
                "UPDATE cost_centers SET committed_twd = ROUND(committed_twd - ?, 2) WHERE id = ?",
                (record["amount_twd"], record["cost_center"]),
            )
            return [_updated(connection, "budget_commitments", commitment_id),
                    _updated(connection, "cost_centers", record["cost_center"])]

        return self._compensate(
            "release_budget_commitment", idempotency_key, case_id, commitment_id, preview,
            table="budget_commitments", document_type="budget_commitment", undo=undo,
        )

    def cancel_sourcing_event(
        self, idempotency_key: str, *, case_id: str, sourcing_event_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_sourcing_event``: without an RFQ the row is deleted."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            _only(not _has(connection, "rfqs", "sourcing_event_id", sourcing_event_id),
                  f"sourcing event {sourcing_event_id!r} has an RFQ")
            return [_deleted(connection, "sourcing_events", record)]

        return self._compensate(
            "cancel_sourcing_event", idempotency_key, case_id, sourcing_event_id, preview,
            table="sourcing_events", document_type="sourcing_event", undo=undo,
        )

    def cancel_rfq(self, idempotency_key: str, *, case_id: str, rfq_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``issue_rfq``: sent and without a quote -> cancelled."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "cancelled":
                return []
            _only(record["status"] == "sent" and not _has(connection, "supplier_quotes", "rfq_id", rfq_id),
                  f"RFQ {rfq_id!r} is {record['status']!r} or has a quote")
            connection.execute("UPDATE rfqs SET status = 'cancelled' WHERE id = ?", (rfq_id,))
            return [_updated(connection, "rfqs", rfq_id)]

        return self._compensate(
            "cancel_rfq", idempotency_key, case_id, rfq_id, preview, table="rfqs", document_type="rfq", undo=undo
        )

    def revoke_award(self, idempotency_key: str, *, case_id: str, rfq_id: str, preview: bool = False) -> dict[str, Any]:
        """Compensation of ``award_quote``: awarded and without a live purchase order -> sent, no awarded quote."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "sent" and record["awarded_quote_id"] is None:
                return []
            ordered = connection.execute(
                "SELECT 1 FROM purchase_orders WHERE rfq_id = ? AND status <> 'cancelled'", (rfq_id,)
            ).fetchone()
            _only(record["status"] == "awarded" and ordered is None,
                  f"RFQ {rfq_id!r} is {record['status']!r} or has a purchase order")
            connection.execute("UPDATE rfqs SET status = 'sent', awarded_quote_id = NULL WHERE id = ?", (rfq_id,))
            return [_updated(connection, "rfqs", rfq_id)]

        return self._compensate(
            "revoke_award", idempotency_key, case_id, rfq_id, preview, table="rfqs", document_type="rfq", undo=undo
        )

    def cancel_purchase_order(
        self, idempotency_key: str, *, case_id: str, po_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``issue_purchase_order``: issued and without a delivery note -> cancelled."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "cancelled":
                return []
            _only(record["status"] == "issued" and not _has(connection, "delivery_notes", "po_id", po_id),
                  f"purchase order {po_id!r} is {record['status']!r} or has a delivery note")
            connection.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?", (po_id,))
            return [_updated(connection, "purchase_orders", po_id)]

        return self._compensate(
            "cancel_purchase_order", idempotency_key, case_id, po_id, preview,
            table="purchase_orders", document_type="purchase_order", undo=undo,
        )

    def reverse_goods_receipt(
        self, idempotency_key: str, *, case_id: str, receipt_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``post_goods_receipt``: a posted receipt without an inspection report is deleted, its
        quantities leave quality inspection, the order's open quantity is recomputed and the journal is mirrored."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            _only(record["status"] == "posted" and not _has(connection, "inspection_reports", "receipt_id", receipt_id),
                  f"goods receipt {receipt_id!r} is {record['status']!r} or has an inspection report")
            journal = _standing_lines(connection, receipt_id)
            changes = [_deleted(connection, "goods_receipts", record)]
            for line in record["lines"]:
                connection.execute(
                    "UPDATE stock_p2p SET in_inspection = ROUND(in_inspection - ?, 6) WHERE id = ?",
                    (float(line["qty"]), line["material_id"]),
                )
                changes.append(_updated(connection, "stock_p2p", line["material_id"]))
            # Recomputed from the other receipts: the receipt floors at 0, so adding back would overstate it.
            order = _row(connection, "purchase_orders", record["po_id"])
            others = connection.execute("SELECT lines FROM goods_receipts WHERE po_id = ?", (record["po_id"],))
            received = sum(
                (Decimal(str(line["qty"])) for (lines,) in others.fetchall() for line in json.loads(lines)), Decimal(0)
            )
            ordered = sum((Decimal(str(line["qty"])) for line in order["lines"]), Decimal(0))
            connection.execute(
                "UPDATE purchase_orders SET open_qty = ? WHERE id = ?",
                (float(max(ordered - received, Decimal(0))), record["po_id"]),
            )
            changes.append(_updated(connection, "purchase_orders", record["po_id"]))
            return changes + _mirror(connection, case_id, receipt_id, journal)

        return self._compensate(
            "reverse_goods_receipt", idempotency_key, case_id, receipt_id, preview,
            table="goods_receipts", document_type="goods_receipt", undo=undo,
        )

    def reverse_inspection_result(
        self, idempotency_key: str, *, case_id: str, inspection_report_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``record_inspection_result``: while the order has no matched or posted invoice, the stock
        returns to quality inspection, the decision is cleared and the receipt is ``posted`` again."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["decision"] is None:
                return []
            receipt = _row(connection, "goods_receipts", record["receipt_id"])
            invoiced = connection.execute(
                "SELECT 1 FROM supplier_invoices WHERE po_id = ? AND status IN ('matched', 'posted')",
                (receipt["po_id"],),
            ).fetchone()
            _only(invoiced is None, f"purchase order {receipt['po_id']!r} has a matched or posted invoice")
            changes = []
            for line in record["lines"]:
                accepted, rejected = float(line["accepted_qty"]), float(line["rejected_qty"])
                connection.execute(
                    "UPDATE stock_p2p SET in_inspection = ROUND(in_inspection + ?, 6), "
                    "unrestricted = ROUND(unrestricted - ?, 6), blocked = ROUND(blocked - ?, 6) WHERE id = ?",
                    (accepted + rejected, accepted, rejected, line["material_id"]),
                )
                changes.append(_updated(connection, "stock_p2p", line["material_id"]))
            connection.execute("UPDATE inspection_reports SET decision = NULL WHERE id = ?", (inspection_report_id,))
            connection.execute("UPDATE goods_receipts SET status = 'posted' WHERE id = ?", (receipt["id"],))
            return [*changes, _updated(connection, "inspection_reports", inspection_report_id),
                    _updated(connection, "goods_receipts", receipt["id"])]

        return self._compensate(
            "reverse_inspection_result", idempotency_key, case_id, inspection_report_id, preview,
            table="inspection_reports", document_type="inspection_report", undo=undo,
        )

    def cancel_supplier_invoice(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``register_supplier_invoice``: a registered invoice is deleted; its inbound document can
        be registered again."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            _only(record["status"] == "registered", f"invoice {invoice_id!r} is {record['status']!r}, not registered")
            source = record["source_document_id"]
            deleted = _deleted(connection, "supplier_invoices", record)
            connection.execute("UPDATE inbound_invoices SET registered = 0 WHERE id = ?", (source,))
            return [deleted, _updated(connection, "inbound_invoices", source)]

        return self._compensate(
            "cancel_supplier_invoice", idempotency_key, case_id, invoice_id, preview,
            table="supplier_invoices", document_type="supplier_invoice", undo=undo,
        )

    def reblock_invoice_match(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``release_invoice_match``: a matched invoice without a payable item is blocked again."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "registered" and record["payment_block"] == "match_pending":
                return []
            _only(record["status"] == "matched" and not _has(connection, "ap_items", "invoice_id", invoice_id),
                  f"invoice {invoice_id!r} is {record['status']!r} or has a payable item")
            connection.execute(
                "UPDATE supplier_invoices SET status = 'registered', payment_block = 'match_pending', "
                "match_result = NULL WHERE id = ?",
                (invoice_id,),
            )
            return [_updated(connection, "supplier_invoices", invoice_id)]

        return self._compensate(
            "reblock_invoice_match", idempotency_key, case_id, invoice_id, preview,
            table="supplier_invoices", document_type="supplier_invoice", undo=undo,
        )

    def reverse_supplier_invoice(
        self, idempotency_key: str, *, case_id: str, ap_item_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``post_supplier_invoice``: an unpaid, never proposed payable is deleted, the invoice is
        ``matched`` again, the budget is committed instead of spent and the journal is mirrored."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            _only(_cents(record["open_twd"]) == _cents(record["original_twd"])
                  and not _has(connection, "payment_proposals", "ap_item_id", ap_item_id),
                  f"AP item {ap_item_id!r} is paid in part or in a payment proposal")
            invoice_id = record["invoice_id"]
            invoice = _row(connection, "supplier_invoices", invoice_id)
            order = _row(connection, "purchase_orders", invoice["po_id"])
            commitment = connection.execute(
                "SELECT id, cost_center, amount_twd FROM budget_commitments WHERE requisition_id = ? "
                "AND status = 'released'",
                (order["requisition_id"],),
            ).fetchone()
            _only(invoice["status"] == "posted" and commitment is not None,
                  f"invoice {invoice_id!r} is not posted with a released budget commitment")
            commitment_id, cost_center, committed = commitment
            journal = _standing_lines(connection, invoice_id)
            changes = [_deleted(connection, "ap_items", record)]
            connection.execute("UPDATE supplier_invoices SET status = 'matched' WHERE id = ?", (invoice_id,))
            connection.execute("UPDATE budget_commitments SET status = 'committed' WHERE id = ?", (commitment_id,))
            connection.execute(
                "UPDATE cost_centers SET committed_twd = ROUND(committed_twd + ?, 2), "
                "spent_twd = ROUND(spent_twd - ?, 2) WHERE id = ?",
                (committed, invoice["net_twd"], cost_center),
            )
            changes += [_updated(connection, "supplier_invoices", invoice_id),
                        _updated(connection, "budget_commitments", commitment_id),
                        _updated(connection, "cost_centers", cost_center)]
            return changes + _mirror(connection, case_id, invoice_id, journal)

        return self._compensate(
            "reverse_supplier_invoice", idempotency_key, case_id, ap_item_id, preview,
            table="ap_items", document_type="ap_item", undo=undo,
        )

    # --- compensations of the payment writes (XAIOS-246) -----------------------------------------

    def cancel_payment_proposal(
        self, idempotency_key: str, *, case_id: str, proposal_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_payment_proposal``: proposed -> cancelled; the AP item can be proposed again."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            if record["status"] == "cancelled":
                return []
            _only(record["status"] == "proposed",
                  f"payment proposal {proposal_id!r} is {record['status']!r}, not proposed")
            connection.execute("UPDATE payment_proposals SET status = 'cancelled' WHERE id = ?", (proposal_id,))
            return [_updated(connection, "payment_proposals", proposal_id)]

        return self._compensate(
            "cancel_payment_proposal", idempotency_key, case_id, proposal_id, preview,
            table="payment_proposals", document_type="payment_proposal", undo=undo,
        )

    def revoke_payment_authorization(
        self, idempotency_key: str, *, case_id: str, proposal_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``authorize_payment_proposal``: authorized and not paid -> proposed, no authorizer."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            # Checked first, so that "proposed already" is never answered for a proposal the bank has a payment of.
            _only(not _has(connection, "bank_payments", "proposal_id", proposal_id),
                  f"payment proposal {proposal_id!r} has a bank payment")
            authorizer = (record["authorized_by"], record["authorized_role"], record["authorized_at"])
            if record["status"] == "proposed" and authorizer == (None, None, None):
                return []
            _only(record["status"] == "authorized",
                  f"payment proposal {proposal_id!r} is {record['status']!r}, not authorized")
            connection.execute(
                "UPDATE payment_proposals SET status = 'proposed', authorized_by = NULL, authorized_role = NULL, "
                "authorized_at = NULL WHERE id = ?",
                (proposal_id,),
            )
            return [_updated(connection, "payment_proposals", proposal_id)]

        return self._compensate(
            "revoke_payment_authorization", idempotency_key, case_id, proposal_id, preview,
            table="payment_proposals", document_type="payment_proposal", undo=undo,
        )

    def reopen_payment_reconciliation(
        self, idempotency_key: str, *, case_id: str, reconciliation_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``close_payment_reconciliation``: the closed record is deleted, nothing else changes."""

        def undo(connection: sqlite3.Connection, record: dict[str, Any]) -> list[dict[str, Any]]:
            return [_deleted(connection, "payment_reconciliations", record)]

        return self._compensate(
            "reopen_payment_reconciliation", idempotency_key, case_id, reconciliation_id, preview,
            table="payment_reconciliations", document_type="payment_reconciliation", undo=undo,
        )
