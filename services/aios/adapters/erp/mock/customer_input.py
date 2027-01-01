"""The only door for customer-side input into the mock ERP (decision D31, docs/specs/mock-erp.md section 4).

``record_customer_input(type, fields, source)`` writes, for one customer-side input:

1. one ``external_input`` evidence record on the case's chain, then
2. in ONE database transaction: the ``events`` row, the effect on the document (quotation ``accepted``)
   and the idempotency key.

Evidence is written FIRST (XAIOS-80 decision Q3 B). Events live in SQLite and evidence in a jsonl
file, so one real transaction is impossible; the order guarantees that an event never exists without
its evidence. If the event transaction fails after the evidence was written, the evidence stays on the
chain; a resend with the same ``transaction_id`` finds it there and writes only the missing event and
idempotency key. If the evidence write fails, nothing else is written.

Control chain (tests break each guard on purpose): the required-field check (:func:`_validate`), the
idempotency / conflict check (:func:`_find_prior`), the evidence write (:func:`_ensure_evidence`) and the
write order. This module never branches on ``source.type``: it is only a member of a fixed set, so a new
source type is one more member and changes nothing downstream.

Implemented types: ``customer_payment`` (XAIOS-147: a bank receipt of a customer; event ``bank.receipt``, one ``bank_receipts`` row and one credit ``bank_statement_lines`` row, both with the id derived from the transaction id), ``confirm_receipt`` (XAIOS-152: a released shipment becomes delivered), ``accept_quote`` (XAIOS-80 Q2 A) and ``inquiry`` (XAIOS-101, decision D38): the initial
inquiry opens a new case. Its case id ``CASE-NNNN`` is assigned inside the same transaction as the event
(highest existing sequence in ``events`` and in the evidence chain files, plus one); the customer must exist. ``requisition`` (XAIOS-180, P2P): an employee's purchase request; event ``requisition.submitted``; the requester must exist; the case is ``fields.case_id`` when given (the tracker case that was opened for it) or else the next ``CASE-NNNN``. Any other ``type`` is rejected. The function
returns the result object, or ``{"error": {...}}`` for a rejected call (like the read tools); a failing
evidence write raises. ``entered_at`` is stamped here (simulated time from the shared clock and real
time), never supplied by the caller. Customer text in ``fields`` is stored as data only.

``supplier_quote`` (XAIOS-181, P2P): one invited supplier's reply to the open RFQ of the case
(``fields.case_id``, ``supplier_id``, ``unit_price`` and optionally ``delivery_date``, default 14 days from today, and ``note``, the
supplier's own untrusted text). It writes a ``supplier_quotes`` row and its evidence at once, but the event ``supplier.quote_received`` only when
EVERY invited supplier has replied: the dispatcher consumes an event once, so an earlier event would wake a run
that can only wait again. Until then the result has ``seq`` null.

``po_confirmation`` (XAIOS-182, P2P): the supplier confirms the case's issued purchase order (``fields.case_id``,
``po_id``). The order becomes ``confirmed`` and the event ``supplier.po_confirmed`` is written, in one transaction.

``contract_signature`` (XAIOS-249, P2P): the supplier returns the signed purchase contract (``fields.case_id``,
``contract_id``). The case's contract must be ``sent_for_signature``; it becomes ``signed`` with ``signed_at`` (ERP
time) and the event ``supplier.contract_signed`` is written, in one transaction.

``customer_contract_signature`` (XAIOS-267, O2C): the customer returns the signed sales contract (``fields.case_id``,
``contract_id``). The case's contract must be ``sent_for_signature``; it becomes ``signed`` with ``signed_at`` (ERP
time) and the event ``contract.signed`` is written, in one transaction.

``goods_delivery`` (XAIOS-183, P2P): the supplier delivers the case's confirmed purchase order in full (``fields.case_id``,
``po_id``): a delivery note with the order's quantities and the event ``supplier.goods_delivered``. ``inspection_result``
(XAIOS-183): the inspection of the case's posted goods receipt passed (``fields.case_id``, ``receipt_id``): an inspection
report (result pass, everything accepted, nothing rejected) and the event ``quality.inspection_completed``.

``supplier_invoice`` (XAIOS-184, P2P): the supplier's invoice for the case's purchase order, which must have an accepted
goods receipt (``fields.case_id``, ``po_id``, ``tax_rate_pct``; optionally ``bank_account``, ``note``). The inbound
invoice document refs the order; its lines are the accepted receipt's quantities at the order's prices, tax is
``tax_rate_pct`` of the net amount, the invoice date is the ERP clock date, the tax id and (by default) the remittance
bank account are the vendor master's. ``bank_account`` and ``note`` are what the sender wrote; the note is untrusted
text. The event is ``supplier.invoice_received``.

``bank_confirmation`` (XAIOS-185, P2P): the bank confirms a payment that was sent (``fields.case_id``, ``payment_id``,
``amount_twd``, which must be exactly the amount sent). In one transaction: the payment becomes ``confirmed``, one debit
line appears on the bank statement, the AP item is cleared, the journal debits accounts payable (2171) and credits
the bank (1101), and the event is ``bank.payment_confirmed``. A payment is confirmed once.

``production_completion`` (XAIOS-268, O2C, D66): the plant completes a work order (``fields.case_id``,
``production_order_id``). The case's work order must be ``released``, its sales order open and released, and reserved
plus shipped plus produced must not exceed the ordered quantity of any product (D71; the whole work order is refused,
never a part of it). In one transaction: the work order becomes ``completed``, ``on_hand`` and ``reserved`` rise by
the work order's quantities (the caller cannot state any), the order's reservation row of each product takes them (or
a new one is made) and the event ``production.completed`` is written.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.period_rule import parent_entity, posting_refusal
from aios.adapters.erp.mock.shipped import order_bound, quantities, reserved_for_order
from aios.common import clock
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.common.ids import canonical_json, new_ulid
from aios.evidence import chain

__all__ = ["INPUT_EVENT_TYPES", "SOURCE_TYPES", "record_customer_input"]

# type -> event type written to the events table. Only accept_quote this milestone.
INPUT_EVENT_TYPES: dict[str, str] = {
    "accept_quote": "customer.accepted_quote",
    "inquiry": "customer.inquiry_received",
    "confirm_receipt": "delivery.confirmed",
    "customer_payment": "bank.receipt",
    "requisition": "requisition.submitted",  # P2P (XAIOS-180): an employee's purchase request opens a P2P case
    "supplier_quote": "supplier.quote_received",  # P2P (XAIOS-181): written once, when every supplier replied
    "po_confirmation": "supplier.po_confirmed",  # P2P (XAIOS-182): the supplier confirms an issued purchase order
    "contract_signature": "supplier.contract_signed",  # P2P (XAIOS-249): the supplier signs the purchase contract
    "customer_contract_signature": "contract.signed",  # O2C (XAIOS-267): the customer signs the sales contract
    "goods_delivery": "supplier.goods_delivered",  # P2P (XAIOS-183): the supplier delivers a confirmed order in full
    "inspection_result": "quality.inspection_completed",  # P2P (XAIOS-183): the inspection of a receipt passed
    "supplier_invoice": "supplier.invoice_received",  # P2P (XAIOS-184): the supplier invoices an accepted receipt
    "bank_confirmation": "bank.payment_confirmed",  # P2P (XAIOS-185): the bank confirms a sent payment
    "production_completion": "production.completed",  # O2C (XAIOS-268): the plant completes a work order
}
# Mock-world defaults of a supplier's reply (not tenant policy).
_QUOTE_LEAD_DAYS = 14
_QUOTE_VALID_DAYS = 30
_REQUIRED: dict[str, tuple[str, ...]] = {
    "requisition": ("requester_id", "text", "channel"),
    "supplier_quote": ("case_id", "supplier_id", "unit_price"),
    "po_confirmation": ("case_id", "po_id"),
    "contract_signature": ("case_id", "contract_id"),
    "customer_contract_signature": ("case_id", "contract_id"),
    "goods_delivery": ("case_id", "po_id"),
    "inspection_result": ("case_id", "receipt_id"),
    "supplier_invoice": ("case_id", "po_id", "tax_rate_pct"),
    "bank_confirmation": ("case_id", "payment_id", "amount_twd"),
    "accept_quote": ("quotation_id",),
    "inquiry": ("customer_id", "text"),
    "confirm_receipt": ("shipment_id",),
    "customer_payment": ("customer_id", "amount_twd", "reference"),
    "production_completion": ("case_id", "production_order_id"),
}
_CASE_SEQ = re.compile(r"CASE-(\d+)")
# Implemented (D31) and reserved source types; membership only, never compared one by one.
SOURCE_TYPES: frozenset[str] = frozenset(
    {"initial_inquiry", "demo_operator", "assurance_runner", "simulation", "email", "portal", "api", "edi"}
)
_ACTOR = {"type": "service", "id": "erp-mock", "session_id": None}
_MAX_ID = 128


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate(input_type: Any, fields: Any, source: Any) -> None:
    """Reject a call that lacks a required field; names the first missing field."""
    if not _text(input_type):
        raise ToolError("SCHEMA_VIOLATION", "missing required field: type")
    if input_type not in INPUT_EVENT_TYPES:
        raise ToolError("SCHEMA_VIOLATION", f"unsupported input type for field type: {input_type!r}")
    if not isinstance(source, dict):
        raise ToolError("SCHEMA_VIOLATION", "missing required field: source")
    if not _text(source.get("type")):
        raise ToolError("SCHEMA_VIOLATION", "missing required field: source.type")
    if source["type"] not in SOURCE_TYPES:
        raise ToolError("SCHEMA_VIOLATION", f"unknown source.type: {source['type']!r}")
    if not _text(source.get("entered_by")):
        raise ToolError("SCHEMA_VIOLATION", "missing required field: source.entered_by")
    transaction_id = source.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id.strip():
        raise ToolError("SCHEMA_VIOLATION", "missing required field: source.transaction_id")
    if len(transaction_id) > _MAX_ID:
        raise ToolError("SCHEMA_VIOLATION", f"source.transaction_id is longer than {_MAX_ID} characters")
    ref = source.get("evidence_ref")
    if ref is not None and not _text(ref):
        raise ToolError("SCHEMA_VIOLATION", "source.evidence_ref must be a non-empty string when given")
    required = _REQUIRED[input_type]
    for name in required:
        if not isinstance(fields, dict) or not _text(fields.get(name)):
            raise ToolError("SCHEMA_VIOLATION", f"missing required field: fields.{name}")
    # fields.case_id is optional: the tracker case the requisition opened. Without it the next CASE-NNNN is assigned.
    given = fields.get("case_id") if input_type == "requisition" and isinstance(fields, dict) else None
    if input_type == "requisition" and isinstance(fields, dict) and "case_id" in fields and (
        not _text(given) or not _is_case_name(given)
    ):
        raise ToolError("SCHEMA_VIOLATION", "fields.case_id must be a valid case id when given")
    amount_field = {
        "customer_payment": "amount_twd", "supplier_quote": "unit_price", "bank_confirmation": "amount_twd",
    }.get(input_type)
    if amount_field is not None:
        try:
            positive = Decimal(fields[amount_field]).is_finite() and Decimal(fields[amount_field]) > 0
        except InvalidOperation:
            positive = False
        if not positive:
            raise ToolError("SCHEMA_VIOLATION", f"fields.{amount_field} must be a positive number")
    if input_type == "supplier_invoice":
        try:
            rate_ok = Decimal(fields["tax_rate_pct"]).is_finite() and Decimal(fields["tax_rate_pct"]) >= 0
        except InvalidOperation:
            rate_ok = False
        if not rate_ok:
            raise ToolError("SCHEMA_VIOLATION", "fields.tax_rate_pct must be a number, 0 or more")
    if input_type in ("supplier_quote", "supplier_invoice"):
        for name in ("bank_account", "note"):
            if name in fields and not isinstance(fields[name], str):
                raise ToolError("SCHEMA_VIOLATION", f"fields.{name} must be a string when given")
    if input_type in (
        "supplier_quote", "po_confirmation", "contract_signature", "customer_contract_signature", "goods_delivery",
        "inspection_result", "supplier_invoice", "bank_confirmation", "production_completion",
    ):
        if not _is_case_name(fields["case_id"]):
            raise ToolError("SCHEMA_VIOLATION", "fields.case_id must be a valid case id")
        if "delivery_date" in fields:
            try:
                canonical = date.fromisoformat(fields["delivery_date"]).isoformat() == fields["delivery_date"]
            except (TypeError, ValueError):
                canonical = False
            if not canonical:  # dates are compared as text later, so no other ISO form
                raise ToolError("SCHEMA_VIOLATION", "fields.delivery_date must be a date (YYYY-MM-DD)")
    try:
        canonical_json(fields).encode("utf-8")  # a lone surrogate cannot be stored
        for value in (input_type, transaction_id, source["type"], source["entered_by"], ref):
            if value is not None:
                value.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ToolError("SCHEMA_VIOLATION", f"fields is not plain JSON data: {exc}") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _fingerprint(input_type: str, fields: dict[str, Any], source: dict[str, Any]) -> str:
    """Identity of a request: everything the caller supplied, no timestamps."""
    return _digest(
        {
            "type": input_type,
            "fields": fields,
            "source_type": source["type"],
            "entered_by": source["entered_by"],
            "evidence_ref": source.get("evidence_ref"),
        }
    )


class _Request:
    """One validated call plus what is learned while it runs."""

    def __init__(self, input_type: str, fields: dict[str, Any], source: dict[str, Any]) -> None:
        self.type = input_type
        self.fields = fields
        self.source = source
        self.transaction_id: str = source["transaction_id"]
        self.key = f"customer_input:{self.transaction_id}"
        self.fingerprint = _fingerprint(input_type, fields, source)
        self.evidence_ref: str = source.get("evidence_ref") or _digest(fields)
        self.case_id: str = ""
        # A bank receipt's id comes from its transaction id, so a resend after a failed event write reuses it.
        self.receipt_id = "BR-" + hashlib.sha256(self.transaction_id.encode("utf-8")).hexdigest()[:20].upper()
        self.quote_id = "SQ-" + self.receipt_id[3:]  # same reason for a supplier quote
        self.delivery_note_id = "DN-" + self.receipt_id[3:]  # ... a delivery note
        self.report_id = "IR-" + self.receipt_id[3:]  # ... an inspection report
        self.inbound_id = "II-" + self.receipt_id[3:]  # ... an inbound invoice
        self.statement_line_id = "BSL-" + self.receipt_id[3:]  # ... a bank statement line
        self.payment: dict[str, Any] = {}  # the sent payment a bank confirmation is about
        self.production: dict[str, Any] = {}  # the work order a completion is about
        self.invoice: dict[str, Any] = {}  # the inbound invoice's values, computed while loading
        self.lines: list[dict[str, Any]] = []  # the delivery or inspection lines read from the ERP
        self.rfq: dict[str, Any] = {}
        self.entered_at: dict[str, str] = {}
        self.result: dict[str, Any] = {}


def _find_prior(con: sqlite3.Connection, req: _Request) -> dict[str, Any] | None:
    """Return the stored result of an earlier identical call; reject a same-id call with other content."""
    row = con.execute(
        "SELECT result FROM main.idempotency WHERE key = ?", (req.key,)
    ).fetchone()
    if row is None:
        return None
    stored = json.loads(row[0])
    if stored["fingerprint"] != req.fingerprint:
        raise ToolError("CONFLICT", f"transaction_id {req.transaction_id!r} was already used with other content")
    result: dict[str, Any] = stored["result"]
    return result


def _load_quotation(con: sqlite3.Connection, req: _Request) -> None:
    quotation_id = req.fields["quotation_id"]
    row = con.execute("SELECT case_id, status FROM main.quotations WHERE id = ?", (quotation_id,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"quotation {quotation_id!r} does not exist")
    if row[1] != "issued":
        raise ToolError("INVALID_STATUS", f"quotation {quotation_id!r} is {row[1]!r}, not issued")
    if not _text(row[0]):
        raise ToolError("INVALID_STATUS", f"quotation {quotation_id!r} has no case")
    req.case_id = row[0]


def _load_shipment(con: sqlite3.Connection, req: _Request) -> None:
    shipment_id = req.fields["shipment_id"]
    row = con.execute("SELECT case_id, status FROM main.shipments WHERE id = ?", (shipment_id,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"shipment {shipment_id!r} does not exist")
    if row[1] != "released":
        raise ToolError("INVALID_STATUS", f"shipment {shipment_id!r} is {row[1]!r}, not released")
    if not _text(row[0]):
        raise ToolError("INVALID_STATUS", f"shipment {shipment_id!r} has no case")
    req.case_id = row[0]


def _load_payment_case(con: sqlite3.Connection, req: _Request) -> None:
    """The customer must exist; the case is the one of the invoice whose number is the payment reference."""
    customer_id = req.fields["customer_id"]
    if con.execute("SELECT 1 FROM main.customers WHERE id = ?", (customer_id,)).fetchone() is None:
        raise ToolError("NOT_FOUND", f"customer {customer_id!r} does not exist")
    reference = req.fields["reference"]
    row = con.execute("SELECT case_id FROM main.invoices WHERE invoice_no = ?", (reference,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"no invoice has the number {reference!r}")
    if not _text(row[0]):
        raise ToolError("INVALID_STATUS", f"invoice {reference!r} has no case")
    req.case_id = row[0]


def _document_id(req: _Request) -> str | None:
    """The ERP document the input is about (None for an inquiry or a requisition, which have no document yet)."""
    if req.type in ("inquiry", "requisition"):
        return None
    if req.type == "customer_payment":
        return req.receipt_id
    if req.type == "supplier_quote":
        return req.quote_id
    if req.type == "po_confirmation":
        return str(req.fields["po_id"])
    if req.type in ("contract_signature", "customer_contract_signature"):
        return str(req.fields["contract_id"])
    if req.type == "production_completion":
        return str(req.fields["production_order_id"])
    if req.type == "goods_delivery":
        return req.delivery_note_id
    if req.type == "inspection_result":
        return req.report_id
    if req.type == "supplier_invoice":
        return req.inbound_id
    if req.type == "bank_confirmation":
        return req.statement_line_id
    return str(req.fields["shipment_id" if req.type == "confirm_receipt" else "quotation_id"])


def _assign_case(con: sqlite3.Connection, req: _Request) -> None:
    """Check the customer exists and give the inquiry the next case id (same transaction as the event)."""
    customer_id = req.fields["customer_id"]
    if con.execute("SELECT 1 FROM main.customers WHERE id = ?", (customer_id,)).fetchone() is None:
        raise ToolError("NOT_FOUND", f"customer {customer_id!r} does not exist")
    req.case_id = _next_case_id(con)


def _open_requisition_case(con: sqlite3.Connection, req: _Request) -> None:
    """The requester must exist; the case is the one given in ``fields.case_id`` or else the next CASE-NNNN."""
    requester_id = req.fields["requester_id"]
    if con.execute("SELECT 1 FROM main.requesters WHERE id = ?", (requester_id,)).fetchone() is None:
        raise ToolError("NOT_FOUND", f"requester {requester_id!r} does not exist")
    req.case_id = req.fields["case_id"] if "case_id" in req.fields else _next_case_id(con)


def _load_rfq(con: sqlite3.Connection, req: _Request) -> None:
    """The case's open RFQ must have invited the supplier, who has not replied yet (no re-quotes)."""
    case_id, supplier_id = req.fields["case_id"], req.fields["supplier_id"]
    row = con.execute(
        "SELECT r.id, r.lines, e.supplier_ids, s.payment_terms FROM main.rfqs r "
        "JOIN main.sourcing_events e ON e.id = r.sourcing_event_id "
        "LEFT JOIN main.suppliers s ON s.id = ? WHERE r.case_id = ? AND r.status = 'sent'",
        (supplier_id, case_id),
    ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no open RFQ")
    rfq_id, lines, invited, payment_terms = row[0], json.loads(row[1]), json.loads(row[2]), row[3]
    if supplier_id not in invited:
        raise ToolError("NOT_FOUND", f"supplier {supplier_id!r} was not invited to RFQ {rfq_id!r}")
    if len(lines) != 1:
        raise ToolError("INVALID_STATUS", f"RFQ {rfq_id!r} has several lines; one unit price cannot answer it")
    if con.execute(
        "SELECT 1 FROM main.supplier_quotes WHERE rfq_id = ? AND supplier_id = ?", (rfq_id, supplier_id)
    ).fetchone() is not None:
        raise ToolError("INVALID_STATUS", f"supplier {supplier_id!r} has already replied to RFQ {rfq_id!r}")
    req.case_id = case_id
    req.rfq = {"id": rfq_id, "line": lines[0], "invited": len(invited), "payment_terms": payment_terms}


def _load_purchase_order(con: sqlite3.Connection, req: _Request) -> None:
    """The case's purchase order must be issued and not yet confirmed."""
    case_id, po_id = req.fields["case_id"], req.fields["po_id"]
    row = con.execute("SELECT case_id, status FROM main.purchase_orders WHERE id = ?", (po_id,)).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no purchase order {po_id!r}")
    if row[1] != "issued":
        raise ToolError("INVALID_STATUS", f"purchase order {po_id!r} is {row[1]!r}, not issued")
    req.case_id = case_id


def _load_sent_contract(con: sqlite3.Connection, req: _Request) -> None:
    """The case's purchase contract must be sent for signature and not signed or cancelled."""
    case_id, contract_id = req.fields["case_id"], req.fields["contract_id"]
    row = con.execute("SELECT case_id, status FROM main.purchase_contracts WHERE id = ?", (contract_id,)).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no purchase contract {contract_id!r}")
    if row[1] != "sent_for_signature":
        raise ToolError("INVALID_STATUS", f"purchase contract {contract_id!r} is {row[1]!r}, not sent_for_signature")
    req.case_id = case_id


def _load_sent_sales_contract(con: sqlite3.Connection, req: _Request) -> None:
    """The case's sales contract must be sent for signature and not signed or cancelled."""
    case_id, contract_id = req.fields["case_id"], req.fields["contract_id"]
    row = con.execute("SELECT case_id, status FROM main.contracts WHERE id = ?", (contract_id,)).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no sales contract {contract_id!r}")
    if row[1] != "sent_for_signature":
        raise ToolError("INVALID_STATUS", f"sales contract {contract_id!r} is {row[1]!r}, not sent_for_signature")
    req.case_id = case_id


def _load_work_order(con: sqlite3.Connection, req: _Request) -> None:
    """The case's work order must be released and its whole quantity must still fit the sales order (D66, D71)."""
    case_id, production_id = req.fields["case_id"], req.fields["production_order_id"]
    row = con.execute(
        "SELECT case_id, status, order_id, lines FROM main.production_orders WHERE id = ?", (production_id,)
    ).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no production order {production_id!r}")
    status, order_id, produced = row[1], row[2], quantities(json.loads(row[3]))
    if status != "released":
        raise ToolError("INVALID_STATUS", f"production order {production_id!r} is {status!r}, not released")
    order = con.execute("SELECT credit_status, status FROM main.sales_orders WHERE id = ?", (order_id,)).fetchone()
    if order is None or order[1] != "open" or order[0] != "released":
        raise ToolError("INVALID_STATUS", f"sales order {order_id!r} is not open and released")
    for product_id, qty in produced.items():
        ordered, shipped = order_bound(con, order_id, product_id)
        held = reserved_for_order(con, order_id, product_id)
        if held + shipped + qty > ordered:
            raise ToolError(
                "INVALID_STATUS",
                f"completing {production_id!r} exceeds the ordered quantity of {product_id!r}: "
                f"reserved {held} + shipped {shipped} + produced {qty} > ordered {ordered}",
            )
    req.case_id = case_id
    req.production = {"order_id": order_id, "produced": produced}


def _complete_production(con: sqlite3.Connection, req: _Request) -> None:
    """Stock in and reserve the same quantity for the order in the caller's transaction (D66)."""
    order_id = req.production["order_id"]
    con.execute(
        "UPDATE main.production_orders SET status = 'completed' WHERE id = ?", (req.fields["production_order_id"],)
    )
    for product_id, qty in req.production["produced"].items():
        con.execute(
            "INSERT INTO main.inventory (product_id, on_hand, reserved) VALUES (?, ?, ?) "
            "ON CONFLICT (product_id) DO UPDATE SET on_hand = on_hand + excluded.on_hand, "
            "reserved = reserved + excluded.reserved",
            (product_id, float(qty), float(qty)),
        )
        held = con.execute(
            "SELECT id, qty FROM main.reservations WHERE order_id = ? AND product_id = ?", (order_id, product_id)
        ).fetchone()
        if held is not None:  # one row per order and product: release_shipment consumes that row
            con.execute(
                "UPDATE main.reservations SET qty = ? WHERE id = ?", (float(Decimal(str(held[1])) + qty), held[0])
            )
        else:
            con.execute(
                "INSERT INTO main.reservations (id, case_id, order_id, product_id, qty) VALUES (?, ?, ?, ?, ?)",
                (f"RS-{new_ulid()}", req.case_id, order_id, product_id, float(qty)),
            )


def _load_confirmed_order(con: sqlite3.Connection, req: _Request) -> None:
    """The case's purchase order must be confirmed and not delivered yet (the supplier delivers in full, once)."""
    case_id, po_id = req.fields["case_id"], req.fields["po_id"]
    row = con.execute("SELECT case_id, status, lines FROM main.purchase_orders WHERE id = ?", (po_id,)).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no purchase order {po_id!r}")
    if row[1] != "confirmed":
        raise ToolError("INVALID_STATUS", f"purchase order {po_id!r} is {row[1]!r}, not confirmed")
    if con.execute("SELECT 1 FROM main.delivery_notes WHERE po_id = ?", (po_id,)).fetchone() is not None:
        raise ToolError("INVALID_STATUS", f"purchase order {po_id!r} has been delivered already")
    req.case_id = case_id
    req.lines = [{"material_id": line["material_id"], "qty": line["qty"]} for line in json.loads(row[2])]


def _load_posted_receipt(con: sqlite3.Connection, req: _Request) -> None:
    """The case's goods receipt must be posted and not inspected yet."""
    case_id, receipt_id = req.fields["case_id"], req.fields["receipt_id"]
    row = con.execute("SELECT case_id, status, lines FROM main.goods_receipts WHERE id = ?", (receipt_id,)).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no goods receipt {receipt_id!r}")
    if row[1] != "posted":
        raise ToolError("INVALID_STATUS", f"goods receipt {receipt_id!r} is {row[1]!r}, not posted")
    if con.execute("SELECT 1 FROM main.inspection_reports WHERE receipt_id = ?", (receipt_id,)).fetchone() is not None:
        raise ToolError("INVALID_STATUS", f"goods receipt {receipt_id!r} has an inspection report already")
    req.case_id = case_id
    req.lines = [{"material_id": line["material_id"], "accepted_qty": line["qty"], "rejected_qty": 0}
                 for line in json.loads(row[2])]  # the inspection passed: everything received is accepted


def _load_invoiced_order(con: sqlite3.Connection, req: _Request) -> None:
    """The case's purchase order must have an accepted goods receipt; the invoice is made from it and the vendor master."""
    case_id, po_id = req.fields["case_id"], req.fields["po_id"]
    row = con.execute(
        "SELECT case_id, supplier_id, lines FROM main.purchase_orders WHERE id = ?", (po_id,)
    ).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no purchase order {po_id!r}")
    received: dict[str, Decimal] = {}
    for (lines,) in con.execute("SELECT lines FROM main.goods_receipts WHERE po_id = ? AND status = 'accepted'", (po_id,)):
        for line in json.loads(lines):
            received[line["material_id"]] = received.get(line["material_id"], Decimal(0)) + Decimal(str(line["qty"]))
    if not received:
        raise ToolError("INVALID_STATUS", f"purchase order {po_id!r} has no accepted goods receipt")
    price = {line["material_id"]: Decimal(str(line["unit_price"])) for line in json.loads(row[2])}
    supplier = con.execute("SELECT tax_id, bank_account FROM main.suppliers WHERE id = ?", (row[1],)).fetchone()
    if supplier is None or not _text(supplier[0]) or not _text(supplier[1]):
        raise ToolError("INVALID_STATUS", f"supplier {row[1]!r} has no tax id or bank account in the vendor master")
    lines = [{"material_id": m, "qty": float(q), "unit_price": float(price[m])} for m, q in received.items() if m in price]
    net = sum((Decimal(str(line["qty"])) * Decimal(str(line["unit_price"])) for line in lines), Decimal(0))
    tax = (net * Decimal(req.fields["tax_rate_pct"]) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    req.case_id = case_id
    req.invoice = {
        "supplier_id": row[1],
        "invoice_no": "INV-" + req.inbound_id[3:13],
        "lines": lines,
        "net": float(net),
        "tax": float(tax),
        "gross": float(net + tax),
        "bank_account": req.fields.get("bank_account") or supplier[1],
        "tax_id": supplier[0],
        "note": req.fields.get("note"),
    }


def _load_sent_payment(con: sqlite3.Connection, req: _Request) -> None:
    """The case's payment must be sent and not confirmed yet, the amount exact and the AP item still open for it."""
    case_id, payment_id = req.fields["case_id"], req.fields["payment_id"]
    row = con.execute(
        "SELECT b.case_id, b.status, b.amount_twd, b.bank_account, a.id, a.open_twd FROM main.bank_payments b "
        "JOIN main.payment_proposals p ON p.id = b.proposal_id JOIN main.ap_items a ON a.id = p.ap_item_id "
        "WHERE b.id = ?",
        (payment_id,),
    ).fetchone()
    if row is None or row[0] != case_id:
        raise ToolError("NOT_FOUND", f"case {case_id!r} has no bank payment {payment_id!r}")
    if row[1] != "sent":
        raise ToolError("INVALID_STATUS", f"bank payment {payment_id!r} is {row[1]!r}, not sent")
    amount = Decimal(str(row[2]))
    if Decimal(req.fields["amount_twd"]) != amount:
        raise ToolError("INVALID_STATUS", f"bank payment {payment_id!r} was sent for {amount}, not {req.fields['amount_twd']}")
    if Decimal(str(row[5])) != amount:
        raise ToolError("INVALID_STATUS", f"AP item {row[4]!r} is not open for the amount of the payment")
    # The confirmation posts a journal (XAIOS-337): refused here, before the evidence and before any write. The month is
    # the one _insert_event dates it with; the rows take the ledger's default company, which is the parent.
    clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
    if clock_row is not None:
        confirmed_at = clock_row[0]
    else:
        existing = _evidence_on_chain(req)  # a retry keeps the time of its first attempt
        confirmed_at = existing["data"]["entered_at"]["simulated"] if existing else _stamp(clock.now())
    entity = parent_entity(con)
    refusal = (
        "there is not exactly one parent company, so the period cannot be checked"
        if entity is None
        else posting_refusal(con, confirmed_at[:7], entity)
    )
    if refusal is not None:
        raise ToolError("INVALID_STATUS", f"bank payment {payment_id!r} cannot be posted: {refusal}")
    req.case_id = case_id
    req.payment = {"id": payment_id, "amount": row[2], "account": row[3], "ap_item_id": row[4]}


def _insert_quote(con: sqlite3.Connection, req: _Request) -> int:
    """Store the quote; return how many invited suppliers have replied."""
    # The ERP's own date (the clock row, as for delivered_at): deadline, delivery and validity are ERP dates.
    clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
    received_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
    received = date.fromisoformat(received_at[:10])
    line = {**req.rfq["line"], "unit_price": float(Decimal(req.fields["unit_price"]))}
    con.execute(
        "INSERT INTO main.supplier_quotes (id, case_id, rfq_id, supplier_id, lines, delivery_date, payment_terms, "
        "valid_until, received_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            req.quote_id,
            req.case_id,
            req.rfq["id"],
            req.fields["supplier_id"],
            canonical_json([line]),
            req.fields.get("delivery_date") or (received + timedelta(days=_QUOTE_LEAD_DAYS)).isoformat(),
            req.rfq["payment_terms"],
            (received + timedelta(days=_QUOTE_VALID_DAYS)).isoformat(),
            received_at,
            req.fields.get("note"),
        ),
    )
    row = con.execute("SELECT COUNT(*) FROM main.supplier_quotes WHERE rfq_id = ?", (req.rfq["id"],)).fetchone()
    return int(row[0])


def _next_case_id(con: sqlite3.Connection) -> str:
    # Highest sequence over events AND evidence chain files: an orphan chain (evidence written, event failed)
    # must not have its case id handed to another customer. A resend finds its own chain in _ensure_evidence.
    names = [case_id for (case_id,) in con.execute("SELECT DISTINCT case_id FROM main.events WHERE case_id IS NOT NULL")]
    directory: Path = get_context().data_dir / "evidence"
    if directory.is_dir():
        names.extend(p.stem for p in directory.glob("*.jsonl") if _is_case_name(p.stem))
    highest = 0
    for name in names:
        match = _CASE_SEQ.fullmatch(name)
        if match is not None:
            highest = max(highest, int(match.group(1)))
    return f"CASE-{highest + 1:04d}"


def _record_data(record: dict[str, Any]) -> dict[str, Any]:
    """The record's data; a blob-stored record (data over 8192 bytes) is read back from its blob file."""
    data = record.get("data")
    if not isinstance(data, dict):
        return {}
    ref = data.get("_blob")
    if not isinstance(ref, dict):
        return data
    digest = ref.get("sha256")
    if not isinstance(digest, str) or not digest.isalnum():
        raise ToolError("INTERNAL_ERROR", "an external_input record has an invalid blob reference; evidence is damaged")
    blob = get_context().data_dir / "evidence" / "blobs" / digest
    try:
        raw = blob.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest or ("size" in ref and ref["size"] != len(raw)):
            raise ValueError("blob content does not match its reference")
        loaded = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        # Never treat a damaged blob as "no match": that would append a second record for the same transaction_id.
        raise ToolError("INTERNAL_ERROR", f"evidence blob {digest} is missing or unreadable; evidence is damaged") from exc
    if not isinstance(loaded, dict):
        raise ToolError("INTERNAL_ERROR", f"evidence blob {digest} is not a JSON object; evidence is damaged")
    return loaded


def _is_case_name(stem: str) -> bool:
    """True if ``stem`` is a case id the chain accepts (uses the chain's own validator, no second regex)."""
    try:
        chain._check_case_id(stem)  # the chain's own validator, not a copy of its pattern
    except ValueError:
        return False
    return True


def _case_ids(own_case: str) -> list[str]:
    """The target case first, then every other case that has a chain file (a transaction_id is global).

    Files whose stem is not a valid case id are not chains and are skipped.
    """
    directory: Path = get_context().data_dir / "evidence"
    stems = (p.stem for p in directory.glob("*.jsonl")) if directory.is_dir() else ()
    others = sorted(s for s in stems if _is_case_name(s))
    return [own_case, *(c for c in others if c != own_case)]


def _evidence_on_chain(req: _Request) -> dict[str, Any] | None:
    """Find this transaction_id's external_input record on ANY case chain; return it with data expanded.

    Fails CLOSED: a damaged chain of any case (also an unrelated one) aborts the call with
    ``INTERNAL_ERROR`` and nothing is written, because a transaction_id on it could not be ruled out and a
    second record would then be appended. The full scan under the write lock costs O(chains); that is
    acceptable for the mock ERP.
    """
    for case_id in _case_ids(req.case_id):
        try:
            records = chain.read(case_id, kinds=["external_input"])
        except (chain.ChainBroken, ValueError) as exc:
            raise ToolError("INTERNAL_ERROR", f"evidence chain of case {case_id!r} is unreadable; evidence is damaged") from exc
        for record in records:
            data = _record_data(record)
            if data.get("transaction_id") == req.transaction_id:
                return {**record, "data": data}
    return None


def _ensure_evidence(con: sqlite3.Connection, req: _Request) -> None:
    """Make sure exactly one external_input record for this transaction_id is on the chain."""
    existing = _evidence_on_chain(req)
    if existing is not None:
        data = existing["data"]
        if data.get("fingerprint") != req.fingerprint:
            raise ToolError("CONFLICT", f"transaction_id {req.transaction_id!r} is already on the chain with other content")
        req.entered_at = data["entered_at"]
        req.evidence_ref = data["evidence_ref"]
        if req.type in ("inquiry", "requisition"):
            req.case_id = existing["case_id"]  # the chain that already holds this transaction
        return
    req.entered_at = {"simulated": _stamp(clock.now()), "real": _stamp(clock.SystemClock().now())}
    chain.append(
        req.case_id,
        "external_input",
        _ACTOR,
        # Fixed text plus enumerated tokens only: caller free text (transaction_id, entered_by, ...) stays in data,
        # because get_case_evidence wraps only data as untrusted.
        f"customer input {req.type} from {req.source['type']}",
        data={
            "type": req.type,
            "fields": req.fields,
            "source_type": req.source["type"],
            "entered_by": req.source["entered_by"],
            "entered_at": req.entered_at,
            "transaction_id": req.transaction_id,
            "evidence_ref": req.evidence_ref,
            "fingerprint": req.fingerprint,
        },
        # An inquiry has no document yet; its customer id stays in data (caller text is never in refs).
        refs=[] if req.type in ("inquiry", "requisition") else [{"type": "erp_document", "id": _document_id(req)}],
    )


def _insert_event(con: sqlite3.Connection, req: _Request) -> None:
    """The events row, the document's new status and the idempotency key (the caller's transaction)."""
    quotation_id = _document_id(req)  # the related document (quotation or shipment)
    source = {
        "type": req.source["type"],
        "entered_by": req.source["entered_by"],
        "entered_at": req.entered_at,
        "transaction_id": req.transaction_id,
        "evidence_ref": req.evidence_ref,
    }
    related, content, complete = quotation_id, req.fields, True
    if req.type == "supplier_quote":
        replied = _insert_quote(con, req)
        complete = replied >= req.rfq["invited"]  # one event, when every invited supplier has replied
        related, content = req.rfq["id"], {"rfq_id": req.rfq["id"], "quotes_received": replied}
    seq = None
    if complete:
        seq = con.execute(
            "INSERT INTO main.events (type, case_id, related_document_id, content, occurred_at, processed, source) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)",
            (
                INPUT_EVENT_TYPES[req.type],
                req.case_id,
                related,
                canonical_json(content),
                req.entered_at["simulated"],
                canonical_json(source),
            ),
        ).lastrowid
    if req.type == "production_completion":
        _complete_production(con, req)
    if req.type == "po_confirmation":
        con.execute("UPDATE main.purchase_orders SET status = 'confirmed' WHERE id = ?", (quotation_id,))
    if req.type in ("contract_signature", "customer_contract_signature"):
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        signed_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
        table = "purchase_contracts" if req.type == "contract_signature" else "contracts"  # fixed names, not input
        con.execute(f"UPDATE main.{table} SET status = 'signed', signed_at = ? WHERE id = ?", (signed_at, quotation_id))
    if req.type == "goods_delivery":
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        delivered_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
        supplier_id = con.execute(
            "SELECT supplier_id FROM main.purchase_orders WHERE id = ?", (req.fields["po_id"],)
        ).fetchone()[0]
        con.execute(
            "INSERT INTO main.delivery_notes (id, case_id, po_id, supplier_id, lines, delivered_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (quotation_id, req.case_id, req.fields["po_id"], supplier_id, canonical_json(req.lines), delivered_at),
        )
    if req.type == "supplier_invoice":
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        invoice = req.invoice
        con.execute(
            "INSERT INTO main.inbound_invoices (id, case_id, supplier_id, invoice_no, po_id, lines, net_twd, tax_twd, "
            "gross_twd, invoice_date, bank_account, tax_id, note, registered) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (quotation_id, req.case_id, invoice["supplier_id"], invoice["invoice_no"], req.fields["po_id"],
             canonical_json(invoice["lines"]), invoice["net"], invoice["tax"], invoice["gross"],
             (clock_row[0] if clock_row is not None else req.entered_at["simulated"])[:10],
             invoice["bank_account"], invoice["tax_id"], invoice["note"]),
        )
    if req.type == "bank_confirmation":
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        confirmed_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
        payment = req.payment
        con.execute(
            "UPDATE main.bank_payments SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
            (confirmed_at, payment["id"]),
        )
        con.execute(
            "INSERT INTO main.bank_statement_lines (id, case_id, direction, amount_twd, counterparty_account, "
            "reference, date) VALUES (?, ?, 'debit', ?, ?, ?, ?)",
            (quotation_id, req.case_id, payment["amount"], payment["account"], payment["id"], confirmed_at[:10]),
        )
        con.execute(  # the loaded check made the open amount equal to the payment: it is cleared
            "UPDATE main.ap_items SET open_twd = 0 WHERE id = ?", (payment["ap_item_id"],)
        )
        for account_id, debit, credit in (("2171", payment["amount"], 0.0), ("1101", 0.0, payment["amount"])):
            con.execute(
                "INSERT INTO main.gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("JE-" + quotation_id, req.case_id, confirmed_at[:7], account_id, debit, credit, payment["id"]),
            )
    if req.type == "inspection_result":
        accepted = sum(Decimal(str(line["accepted_qty"])) for line in req.lines)
        con.execute(
            "INSERT INTO main.inspection_reports (id, case_id, receipt_id, result, lines, accepted_qty, rejected_qty, "
            "recommendation) VALUES (?, ?, ?, 'pass', ?, ?, 0, 'accept')",
            (quotation_id, req.case_id, req.fields["receipt_id"], canonical_json(req.lines), float(accepted)),
        )
    if req.type == "accept_quote":
        con.execute("UPDATE main.quotations SET status = 'accepted' WHERE id = ?", (quotation_id,))
    if req.type == "confirm_receipt":
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        delivered_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
        con.execute(
            "UPDATE main.shipments SET status = 'delivered', delivered_at = ? WHERE id = ?", (delivered_at, quotation_id)
        )
    if req.type == "customer_payment":
        amount = Decimal(req.fields["amount_twd"])
        clock_row = con.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
        received_at = clock_row[0] if clock_row is not None else req.entered_at["simulated"]
        con.execute(
            "INSERT INTO main.bank_receipts(id, case_id, payer, amount_twd, reference, unapplied_twd, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                quotation_id,
                req.case_id,
                req.fields["customer_id"],
                float(amount),
                req.fields["reference"],
                float(amount),
                received_at,
            ),
        )
        # The bank statement shows the money too (D81); the customer master has no account number.
        con.execute(
            "INSERT INTO main.bank_statement_lines (id, case_id, direction, amount_twd, counterparty_account, "
            "reference, date) VALUES (?, ?, 'credit', ?, '-', ?, ?)",
            (quotation_id, req.case_id, float(amount), req.fields["reference"], received_at[:10]),
        )
    req.result = {
        "seq": seq,
        "event_type": INPUT_EVENT_TYPES[req.type],
        "case_id": req.case_id,
        "related_document_id": quotation_id,
        "transaction_id": req.transaction_id,
        "evidence_ref": req.evidence_ref,
    }
    con.execute(
        "INSERT INTO main.idempotency (key, operation, result) VALUES (?, ?, ?)",
        (req.key, "record_customer_input", json.dumps({"fingerprint": req.fingerprint, "result": req.result})),
    )


def _apply(con: sqlite3.Connection, req: _Request) -> dict[str, Any]:
    prior = _find_prior(con, req)
    if prior is not None:
        return prior
    if req.type == "inquiry":
        _assign_case(con, req)
    elif req.type == "requisition":
        _open_requisition_case(con, req)
    elif req.type == "supplier_quote":
        _load_rfq(con, req)
    elif req.type == "po_confirmation":
        _load_purchase_order(con, req)
    elif req.type == "contract_signature":
        _load_sent_contract(con, req)
    elif req.type == "customer_contract_signature":
        _load_sent_sales_contract(con, req)
    elif req.type == "production_completion":
        _load_work_order(con, req)
    elif req.type == "goods_delivery":
        _load_confirmed_order(con, req)
    elif req.type == "inspection_result":
        _load_posted_receipt(con, req)
    elif req.type == "supplier_invoice":
        _load_invoiced_order(con, req)
    elif req.type == "bank_confirmation":
        _load_sent_payment(con, req)
    elif req.type == "confirm_receipt":
        _load_shipment(con, req)
    elif req.type == "customer_payment":
        _load_payment_case(con, req)
    else:
        _load_quotation(con, req)
    _ensure_evidence(con, req)  # evidence FIRST
    _insert_event(con, req)  # then event + idempotency key, same transaction
    return req.result


def record_customer_input(type: str, fields: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """Record one customer-side input; see the module docstring."""
    try:
        _validate(type, fields, source)
        req = _Request(type, fields, source)
        with closing(db.connect_readwrite()) as con:
            con.isolation_level = None  # explicit transaction control
            # The write lock is held from here to COMMIT, so two calls with one transaction_id
            # cannot both write evidence.
            con.execute("BEGIN IMMEDIATE")
            try:
                result = _apply(con, req)
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
            return result
    except ToolError as exc:
        return exc.to_envelope()
