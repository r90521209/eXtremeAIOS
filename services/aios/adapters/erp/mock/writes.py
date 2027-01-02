"""Mock ERP write operations. ONLY the gateway may call them; no MCP tool may reach this module.

One method per ``erp_op`` and ``compensation`` of config/processes/o2c/actions.yaml; so far those
of ``quote.issue``: :meth:`MockErpWriter.create_quotation` and
:meth:`MockErpWriter.cancel_quotation`, plus the compensations :meth:`MockErpWriter.cancel_contract`,
:meth:`MockErpWriter.cancel_production_order`, :meth:`MockErpWriter.reverse_revenue_journal`,
:meth:`MockErpWriter.withdraw_revenue_report`, :meth:`MockErpWriter.reopen_reconciliation`,
:meth:`MockErpWriter.cancel_sales_order`, :meth:`MockErpWriter.set_order_credit_status_hold`,
:meth:`MockErpWriter.release_reservation`, :meth:`MockErpWriter.issue_credit_note` and
:meth:`MockErpWriter.reverse_payment_application`, and the writes :meth:`MockErpWriter.create_sales_order`
(``sales_order.create``), :meth:`MockErpWriter.set_order_credit_status` (``credit.decide``), :meth:`MockErpWriter.reserve_stock` (``stock.reserve``), :meth:`MockErpWriter.release_shipment` (``shipment.release``), :meth:`MockErpWriter.issue_invoice` (``invoice.issue``), :meth:`MockErpWriter.apply_payment` (``payment.apply``), :meth:`MockErpWriter.close_reconciliation` (``reconciliation.close``), :meth:`MockErpWriter.create_contract` (``contract.finalize``), :meth:`MockErpWriter.create_production_order` (``production_order.create``) and :meth:`MockErpWriter.outbox_send` (``message.send``; it only writes an
outbox row, the recipient comes from the customer master, nothing is sent). Every method takes an idempotency key and ``preview``, and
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
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db
from aios.adapters.erp.mock.period_rule import ledger_posting_refusal
from aios.adapters.erp.mock.shipped import (
    order_bound,
    quantities,
    reserved_for_order,
    shipped_by_product,
)
from aios.adapters.erp.mock.standing import standing_posting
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

OPERATIONS = ("create_quotation", "cancel_quotation", "create_sales_order", "set_order_credit_status", "reserve_stock", "release_shipment", "issue_invoice", "apply_payment", "close_reconciliation", "post_revenue_journal", "publish_revenue_report", "reverse_revenue_journal", "withdraw_revenue_report", "reopen_reconciliation", "cancel_sales_order", "set_order_credit_status_hold", "release_reservation", "issue_credit_note", "reverse_payment_application", "create_contract", "cancel_contract", "create_production_order", "cancel_production_order", "outbox_send")
PREVIEW_ID = "PREVIEW"


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntegrityRejected("input", f"{name} must be a non-empty string, got {value!r}")
    return value


def _check_case(connection: sqlite3.Connection, table: str, document_id: str, case_id: str) -> None:
    """Refuse a document of another case (D68); a missing document is left to the caller's own check."""
    row = connection.execute(f"SELECT case_id FROM {table} WHERE id = ?", (document_id,)).fetchone()
    if row is not None and row[0] != case_id:
        raise IntegrityRejected("reference", f"{document_id!r} belongs to another case")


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


def _document(connection: sqlite3.Connection, table: str, document_id: str) -> dict[str, Any]:
    cursor = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (document_id,))
    record = dict(zip((column[0] for column in cursor.description), cursor.fetchone(), strict=True))
    if record.get("lines") is not None:
        record["lines"] = json.loads(record["lines"])
    for column in ("supplier_id", "attachment"):  # outbox columns of P2P; an O2C row looks as before
        if record.get(column) is None:
            record.pop(column, None)
    return record


def _require_open_period(connection: sqlite3.Connection, period: str) -> None:
    """Refuse an O2C or P2P posting into a period that takes none; call it before the transaction's first write."""
    reason = ledger_posting_refusal(connection, period)
    if reason is not None:
        raise IntegrityRejected("state", reason)


def _post_journal(
    connection: sqlite3.Connection, entry_no: str, *, case_id: str, period: str, reference_id: str,
    lines: Iterable[tuple[str, Decimal, Decimal]],
) -> list[dict[str, Any]]:
    """Insert the (account, debit, credit) lines of one journal and return its ``changes`` rows."""
    for account_id, debit, credit in lines:
        connection.execute(
            "INSERT INTO gl_entries (entry_no, case_id, period, account_id, debit, credit, reference_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (entry_no, case_id, period, account_id, float(debit), float(credit), reference_id),
        )
    cursor = connection.execute(
        "SELECT entry_no, case_id, period, account_id, debit, credit, reference_id FROM gl_entries "
        "WHERE entry_no = ? AND reference_id = ? ORDER BY rowid", (entry_no, reference_id)
    )
    columns = [column[0] for column in cursor.description]
    return [
        {"table": "gl_entries", "action": "insert", "row": dict(zip(columns, row, strict=True))}
        for row in cursor.fetchall()
    ]


def _reversal_no(entry_no: str) -> str:
    return f"REV-{entry_no}"


def _is_reversed(connection: sqlite3.Connection, entry_no: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM gl_entries WHERE entry_no = ?", (_reversal_no(entry_no),)
    ).fetchone() is not None


def _reverse_journal(
    connection: sqlite3.Connection, entry_no: str, *, case_id: str, period: str, reference_id: str
) -> list[dict[str, Any]]:
    """Post every line of ``entry_no`` again with debit and credit swapped, under ``REV-<entry_no>``."""
    lines = connection.execute(
        "SELECT account_id, debit, credit FROM gl_entries WHERE entry_no = ? ORDER BY rowid", (entry_no,)
    ).fetchall()
    return _post_journal(
        connection, _reversal_no(entry_no), case_id=case_id, period=period, reference_id=reference_id,
        lines=[(account_id, Decimal(str(credit)), Decimal(str(debit))) for account_id, debit, credit in lines],
    )


def _order_state(connection: sqlite3.Connection, case_id: str, order_id: str) -> tuple[str, str]:
    """(status, credit status) of a sales order of the case."""
    _text("case_id", case_id)
    _text("order_id", order_id)
    row = connection.execute("SELECT status, credit_status FROM sales_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise IntegrityRejected("reference", f"sales order {order_id!r} does not exist")
    _check_case(connection, "sales_orders", order_id, case_id)
    return row[0], row[1]


def _invoice_state(connection: sqlite3.Connection, case_id: str, invoice_id: str) -> tuple[str, str, str, float, float]:
    """(status, order, AR item, original amount, open amount) of an invoice of the case."""
    _text("case_id", case_id)
    _text("invoice_id", invoice_id)
    row = connection.execute(
        "SELECT i.status, i.order_id, a.id, a.original_twd, a.open_twd FROM invoices i "
        "JOIN ar_items a ON a.invoice_id = i.id WHERE i.id = ?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise IntegrityRejected("reference", f"invoice {invoice_id!r} with an AR item does not exist")
    _check_case(connection, "invoices", invoice_id, case_id)
    return row[0], row[1], row[2], row[3], row[4]


def _require_no_follow_up(connection: sqlite3.Connection, order_id: str, *tables: str) -> None:
    """Refuse to undo a write of an order that later work already builds on (``tables`` are names of this module).

    A cancelled production order is no such work.
    """
    for table in tables:
        live = " AND status <> 'cancelled'" if table == "production_orders" else ""
        if connection.execute(f"SELECT 1 FROM {table} WHERE order_id = ?{live}", (order_id,)).fetchone() is not None:
            raise IntegrityRejected("state", f"sales order {order_id!r} has {table.replace('_', ' ')} already")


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

    def create_sales_order(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        customer_id: str,
        source_document_id: str,
        lines: list[dict[str, Any]],
        payment_terms: str,
        requested_date: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Create an open, credit-held sales order from an accepted quotation or signed contract of the same customer.

        A contract stands for its quotation (XAIOS-267): the quotation and all its contracts are one source, so only
        one of them can have an open order. The order keeps the id it was given.
        """
        request = {
            "case_id": case_id,
            "customer_id": customer_id,
            "source_document_id": source_document_id,
            "lines": lines,
            "payment_terms": payment_terms,
            "requested_date": requested_date,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "customer_id", "source_document_id", "payment_terms"):
                _text(name, request[name])
            if requested_date is not None:
                _text("requested_date", requested_date)
            row = connection.execute("SELECT status FROM customers WHERE id = ?", (customer_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"customer {customer_id!r} does not exist")
            if row[0] != "active":
                raise IntegrityRejected("state", f"customer {customer_id!r} is {row[0]!r}, not active")
            quote_id = source_document_id
            # The source named by the caller, contract or quotation, must be this case's.
            _check_case(connection, "contracts", source_document_id, case_id)
            _check_case(connection, "quotations", source_document_id, case_id)
            contract = connection.execute(
                "SELECT quote_id, status FROM contracts WHERE id = ?", (source_document_id,)
            ).fetchone()
            if contract is not None:
                if contract[1] != "signed":
                    raise IntegrityRejected("state", f"contract {source_document_id!r} is {contract[1]!r}, not signed")
                quote_id = contract[0]
            source = _quotation(connection, quote_id)
            if source is None:
                raise IntegrityRejected("reference", f"quotation or contract {source_document_id!r} does not exist")
            if source["customer_id"] != customer_id:
                raise IntegrityRejected("reference", f"quotation {quote_id!r} belongs to another customer")
            if source["status"] != "accepted":
                raise IntegrityRejected("state", f"quotation {quote_id!r} is {source['status']!r}, not accepted")
            if (
                connection.execute(
                    "SELECT 1 FROM sales_orders WHERE status = 'open' AND (source_document_id = ? "
                    "OR source_document_id IN (SELECT id FROM contracts WHERE quote_id = ?))",
                    (quote_id, quote_id),
                ).fetchone()
                is not None
            ):
                raise IntegrityRejected("state", f"quotation {quote_id!r} already has an open sales order")
            _check_lines(connection, lines)
            order_id = PREVIEW_ID if preview else f"SO-{new_ulid()}"
            connection.execute(
                "INSERT INTO sales_orders (id, case_id, customer_id, source_document_id, lines, "
                "payment_terms, credit_status, status, requested_date) "
                "VALUES (?, ?, ?, ?, ?, ?, 'credit_hold', 'open', ?)",
                (
                    order_id,
                    case_id,
                    customer_id,
                    source_document_id,
                    canonical_json(lines),
                    payment_terms,
                    requested_date,
                ),
            )
            row_after = _document(connection, "sales_orders", order_id)
            return {
                "document_type": "sales_order",
                "document_id": order_id,
                "changes": [{"table": "sales_orders", "action": "insert", "row": row_after}],
            }

        return execute(
            "create_sales_order", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def set_order_credit_status(
        self, idempotency_key: str, *, case_id: str, order_id: str, credit_status: str, preview: bool = False
    ) -> dict[str, Any]:
        """Release a credit-held open sales order (``credit_hold`` to ``released``); releasing a released order is a no-op."""

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            if credit_status != "released":
                raise IntegrityRejected("input", f"credit_status must be 'released', got {credit_status!r}")
            row = connection.execute(
                "SELECT credit_status, status FROM sales_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"sales order {order_id!r} does not exist")
            _check_case(connection, "sales_orders", order_id, case_id)
            if row[1] != "open":
                raise IntegrityRejected("state", f"sales order {order_id!r} is {row[1]!r}, not open")
            result = {"document_type": "sales_order", "document_id": order_id}
            if row[0] == "released":
                return {**result, "changes": []}
            if row[0] != "credit_hold":
                raise IntegrityRejected(
                    "state", f"sales order {order_id!r} has credit status {row[0]!r}, not credit_hold"
                )
            connection.execute("UPDATE sales_orders SET credit_status = 'released' WHERE id = ?", (order_id,))
            row_after = _document(connection, "sales_orders", order_id)
            return {**result, "changes": [{"table": "sales_orders", "action": "update", "row": row_after}]}

        return execute(
            "set_order_credit_status",
            idempotency_key,
            {"case_id": case_id, "order_id": order_id, "credit_status": credit_status},
            apply,
            preview=preview,
            faults=self._faults,
        )

    def reserve_stock(
        self, idempotency_key: str, *, case_id: str, order_id: str, lines: list[dict[str, Any]], preview: bool = False
    ) -> dict[str, Any]:
        """Reserve stock for a released open order: one transaction raises ``inventory.reserved`` and writes the reservations."""
        request = {"case_id": case_id, "order_id": order_id, "lines": lines}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            order = connection.execute(
                "SELECT credit_status, status FROM sales_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise IntegrityRejected("reference", f"sales order {order_id!r} does not exist")
            _check_case(connection, "sales_orders", order_id, case_id)
            if order[1] != "open" or order[0] != "released":
                raise IntegrityRejected(
                    "state", f"sales order {order_id!r} is {order[1]!r} with credit status {order[0]!r}, not open and released"
                )
            _check_lines(connection, lines)
            changes: list[dict[str, Any]] = []
            for line in lines:
                product_id, qty = line["product_id"], Decimal(str(line["qty"]))
                if (
                    connection.execute(
                        "SELECT 1 FROM reservations WHERE order_id = ? AND product_id = ?", (order_id, product_id)
                    ).fetchone()
                    is not None
                ):
                    raise IntegrityRejected("state", f"order {order_id!r} already has a reservation for {product_id!r}")
                ordered, shipped = order_bound(connection, order_id, product_id)
                held = reserved_for_order(connection, order_id, product_id)
                if held + qty + shipped > ordered:
                    raise IntegrityRejected(
                        "inventory",
                        f"reserving {qty} of {product_id!r} (reserved {held}, shipped {shipped}) exceeds the ordered {ordered}",
                    )
                stock = connection.execute(
                    "SELECT on_hand, reserved FROM inventory WHERE product_id = ?", (product_id,)
                ).fetchone()
                if stock is None or Decimal(str(stock[0])) - Decimal(str(stock[1])) < qty:
                    raise IntegrityRejected("inventory", f"not enough available stock of {product_id!r} for {qty}")
                connection.execute(
                    "UPDATE inventory SET reserved = reserved + ? WHERE product_id = ?", (float(qty), product_id)
                )
                reservation_id = PREVIEW_ID if preview else f"RS-{new_ulid()}"
                connection.execute(
                    "INSERT INTO reservations (id, case_id, order_id, product_id, qty) VALUES (?, ?, ?, ?, ?)",
                    (reservation_id, case_id, order_id, product_id, float(qty)),
                )
                changes.append({
                    "table": "reservations", "action": "insert",
                    "row": {"id": reservation_id, "order_id": order_id, "product_id": product_id, "qty": float(qty)},
                })
            return {"document_type": "sales_order", "document_id": order_id, "changes": changes}

        return execute("reserve_stock", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def release_shipment(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        order_id: str,
        lines: list[dict[str, Any]],
        ship_to: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Release a shipment: one transaction inserts it, lowers ``on_hand`` and ``reserved`` and consumes the reservation."""
        request = {"case_id": case_id, "order_id": order_id, "lines": lines, "ship_to": ship_to}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            _text("ship_to", ship_to)
            order = connection.execute(
                "SELECT credit_status, status FROM sales_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise IntegrityRejected("reference", f"sales order {order_id!r} does not exist")
            _check_case(connection, "sales_orders", order_id, case_id)
            if order[1] != "open" or order[0] != "released":
                raise IntegrityRejected(
                    "state", f"sales order {order_id!r} is {order[1]!r} with credit status {order[0]!r}, not open and released"
                )
            _check_lines(connection, lines)
            wanted: dict[str, Decimal] = {}
            for line in lines:
                wanted[line["product_id"]] = wanted.get(line["product_id"], Decimal(0)) + Decimal(str(line["qty"]))
            changes: list[dict[str, Any]] = []
            for product_id, qty in wanted.items():
                ordered, shipped = order_bound(connection, order_id, product_id)
                if shipped + qty > ordered:
                    raise IntegrityRejected(
                        "inventory", f"shipping {qty} of {product_id!r} (shipped {shipped}) exceeds the ordered {ordered}"
                    )
                reservation = connection.execute(
                    "SELECT id, qty FROM reservations WHERE order_id = ? AND product_id = ?", (order_id, product_id)
                ).fetchone()
                if reservation is None or Decimal(str(reservation[1])) < qty:
                    raise IntegrityRejected("inventory", f"order {order_id!r} has less than {qty} of {product_id!r} reserved")
                stock = connection.execute(
                    "SELECT on_hand, reserved FROM inventory WHERE product_id = ?", (product_id,)
                ).fetchone()
                if stock is None or Decimal(str(stock[0])) < qty or Decimal(str(stock[1])) < qty:
                    raise IntegrityRejected("inventory", f"stock of {product_id!r} is below the shipped {qty}")
                connection.execute(
                    "UPDATE inventory SET on_hand = on_hand - ?, reserved = reserved - ? WHERE product_id = ?",
                    (float(qty), float(qty), product_id),
                )
                left = Decimal(str(reservation[1])) - qty
                if left > 0:
                    connection.execute("UPDATE reservations SET qty = ? WHERE id = ?", (float(left), reservation[0]))
                else:
                    connection.execute("DELETE FROM reservations WHERE id = ?", (reservation[0],))
            clock = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            released_at = clock[0] if clock is not None else connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            shipment_id = PREVIEW_ID if preview else f"SH-{new_ulid()}"
            connection.execute(
                "INSERT INTO shipments (id, order_id, case_id, lines, ship_to, status, released_at) "
                "VALUES (?, ?, ?, ?, ?, 'released', ?)",
                (shipment_id, order_id, case_id, canonical_json(lines), ship_to, released_at),
            )
            changes.append({"table": "shipments", "action": "insert", "row": _document(connection, "shipments", shipment_id)})
            for product_id in wanted:
                row = connection.execute(
                    "SELECT product_id, on_hand, reserved FROM inventory WHERE product_id = ?", (product_id,)
                ).fetchone()
                changes.append({
                    "table": "inventory", "action": "update",
                    "row": {"product_id": row[0], "on_hand": row[1], "reserved": row[2]},
                })
            return {"document_type": "shipment", "document_id": shipment_id, "changes": changes}

        return execute("release_shipment", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def issue_invoice(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        order_id: str,
        shipment_id: str,
        subtotal_twd: Decimal,
        tax_twd: Decimal,
        total_twd: Decimal,
        due_date: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Issue the invoice of a shipment; one transaction inserts the invoice and its AR item.

        The amounts are computed by the gateway; the ERP only checks that they add up. No journal
        entry and no change of the customer's AR totals (out of scope of XAIOS-146).
        """
        request = {
            "case_id": case_id, "order_id": order_id, "shipment_id": shipment_id,
            "subtotal_twd": str(subtotal_twd), "tax_twd": str(tax_twd), "total_twd": str(total_twd), "due_date": due_date,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            _text("shipment_id", shipment_id)
            _text("due_date", due_date)
            if Decimal(str(subtotal_twd)) + Decimal(str(tax_twd)) != Decimal(str(total_twd)):
                raise IntegrityRejected("input", "subtotal plus tax must equal the total")
            shipment = connection.execute("SELECT order_id FROM shipments WHERE id = ?", (shipment_id,)).fetchone()
            if shipment is None:
                raise IntegrityRejected("reference", f"shipment {shipment_id!r} does not exist")
            _check_case(connection, "shipments", shipment_id, case_id)
            if shipment[0] != order_id:
                raise IntegrityRejected("reference", f"shipment {shipment_id!r} belongs to another order")
            if connection.execute("SELECT 1 FROM invoices WHERE shipment_id = ?", (shipment_id,)).fetchone() is not None:
                raise IntegrityRejected("state", f"shipment {shipment_id!r} is invoiced already")
            clock = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            issued_at = clock[0] if clock is not None else connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            invoice_id = PREVIEW_ID if preview else f"INV-{new_ulid()}"
            item_id = PREVIEW_ID if preview else f"AR-{new_ulid()}"
            connection.execute(
                "INSERT INTO invoices (id, invoice_no, order_id, shipment_id, case_id, subtotal_twd, tax_twd, "
                "total_twd, due_date, status, issued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?)",
                (invoice_id, invoice_id, order_id, shipment_id, case_id, float(subtotal_twd), float(tax_twd),
                 float(total_twd), due_date, issued_at),
            )
            connection.execute(
                "INSERT INTO ar_items (id, invoice_id, original_twd, open_twd) VALUES (?, ?, ?, ?)",
                (item_id, invoice_id, float(total_twd), float(total_twd)),
            )
            changes = [
                {"table": "invoices", "action": "insert", "row": _document(connection, "invoices", invoice_id)},
                {"table": "ar_items", "action": "insert", "row": _document(connection, "ar_items", item_id)},
            ]
            return {"document_type": "invoice", "document_id": invoice_id, "changes": changes}

        return execute("issue_invoice", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def apply_payment(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        receipt_id: str,
        invoice_id: str,
        amount_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Apply a bank receipt to an invoice: one transaction lowers the AR open amount and the receipt's
        unapplied amount, inserts one payment application and posts one balanced journal (debit 1101, credit 1191,
        the applied amount, period of the application). The journal references the receipt, not the invoice: an
        invoice reference means "revenue is posted". ``customers.ar_open_twd`` is untouched."""
        request = {"case_id": case_id, "receipt_id": receipt_id, "invoice_id": invoice_id, "amount_twd": str(amount_twd)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("receipt_id", receipt_id)
            _text("invoice_id", invoice_id)
            amount = Decimal(str(amount_twd))
            if amount <= 0:
                raise IntegrityRejected("input", f"amount_twd must be positive, got {amount_twd!r}")
            receipt = connection.execute("SELECT unapplied_twd FROM bank_receipts WHERE id = ?", (receipt_id,)).fetchone()
            if receipt is None:
                raise IntegrityRejected("reference", f"bank receipt {receipt_id!r} does not exist")
            _check_case(connection, "invoices", invoice_id, case_id)  # a bank receipt belongs to no case (D68)
            item = connection.execute("SELECT id, open_twd FROM ar_items WHERE invoice_id = ?", (invoice_id,)).fetchone()
            if item is None:
                raise IntegrityRejected("reference", f"invoice {invoice_id!r} has no AR item")
            if Decimal(str(receipt[0])) < amount:
                raise IntegrityRejected("state", f"bank receipt {receipt_id!r} has less than {amount} unapplied")
            if Decimal(str(item[1])) < amount:
                raise IntegrityRejected("state", f"invoice {invoice_id!r} has less than {amount} open")
            clock = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            applied_at = clock[0] if clock is not None else connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            _require_open_period(connection, applied_at[:7])
            connection.execute(
                "UPDATE ar_items SET open_twd = ? WHERE id = ?", (float(Decimal(str(item[1])) - amount), item[0])
            )
            connection.execute(
                "UPDATE bank_receipts SET unapplied_twd = ? WHERE id = ?", (float(Decimal(str(receipt[0])) - amount), receipt_id)
            )
            application_id = PREVIEW_ID if preview else f"PA-{new_ulid()}"
            connection.execute(
                "INSERT INTO payment_applications (id, case_id, receipt_id, invoice_id, amount_twd, applied_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (application_id, case_id, receipt_id, invoice_id, float(amount), applied_at),
            )
            entry_no = PREVIEW_ID if preview else f"JE-{new_ulid()}"
            journal = _post_journal(
                connection, entry_no, case_id=case_id, period=applied_at[:7], reference_id=receipt_id,
                lines=(("1101", amount, Decimal(0)), ("1191", Decimal(0), amount)),
            )
            changes = [
                {"table": t, "action": a, "row": _document(connection, t, k)}
                for t, a, k in (
                    ("ar_items", "update", item[0]),
                    ("bank_receipts", "update", receipt_id),
                    ("payment_applications", "insert", application_id),
                )
            ]
            return {"document_type": "invoice", "document_id": invoice_id, "changes": changes + journal}

        return execute("apply_payment", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def close_reconciliation(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        order_id: str,
        difference_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Close the reconciliation of an order: one transaction inserts one ``closed`` reconciliation row
        (the difference is the gateway's derived value). One closed row per order; a second one is rejected."""
        request = {"case_id": case_id, "order_id": order_id, "difference_twd": str(difference_twd)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            difference = Decimal(str(difference_twd))
            if connection.execute("SELECT 1 FROM sales_orders WHERE id = ?", (order_id,)).fetchone() is None:
                raise IntegrityRejected("reference", f"order {order_id!r} does not exist")
            _check_case(connection, "sales_orders", order_id, case_id)
            if connection.execute(
                "SELECT 1 FROM reconciliations WHERE order_id = ? AND status = 'closed'", (order_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"order {order_id!r} is reconciled already")
            clock = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            closed_at = clock[0] if clock is not None else connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            reconciliation_id = PREVIEW_ID if preview else f"RC-{new_ulid()}"
            connection.execute(
                "INSERT INTO reconciliations (id, order_id, case_id, status, difference_twd, closed_at) "
                "VALUES (?, ?, ?, 'closed', ?, ?)",
                (reconciliation_id, order_id, case_id, float(difference), closed_at),
            )
            row = _document(connection, "reconciliations", reconciliation_id)
            return {
                "document_type": "reconciliation",
                "document_id": reconciliation_id,
                "changes": [{"table": "reconciliations", "action": "insert", "row": row}],
            }

        return execute("close_reconciliation", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def post_revenue_journal(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        invoice_id: str,
        period: str,
        amount_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Post the revenue of an invoice: one transaction inserts one balanced journal (one ``entry_no``): debit 1191
        accounts receivable with the total including VAT, credit 4101 sales revenue with the amount excluding VAT and
        credit 2204 output VAT with the tax (no 2204 line when the tax is 0). The three amounts are read from the
        invoice; ``amount_twd`` must equal the amount excluding VAT. One standing journal per invoice; a second is
        rejected (a reversed one does not stand)."""
        request = {"case_id": case_id, "invoice_id": invoice_id, "period": period, "amount_twd": str(amount_twd)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("invoice_id", invoice_id)
            _text("period", period)
            amount = Decimal(str(amount_twd))
            invoice = connection.execute(
                "SELECT subtotal_twd, tax_twd, total_twd, status FROM invoices WHERE id = ?", (invoice_id,)
            ).fetchone()
            if invoice is None:
                raise IntegrityRejected("reference", f"invoice {invoice_id!r} does not exist")
            _check_case(connection, "invoices", invoice_id, case_id)
            if invoice[3] != "issued":
                raise IntegrityRejected("state", f"invoice {invoice_id!r} is {invoice[3]!r}, not issued")
            net, tax, gross = (Decimal(str(value)).quantize(Decimal("0.01")) for value in invoice[:3])
            if amount <= 0 or amount != net:
                raise IntegrityRejected("input", "amount_twd must equal the invoice amount excluding VAT")
            if gross != net + tax:
                raise IntegrityRejected("state", f"invoice {invoice_id!r}: total is not the net amount plus tax")
            if connection.execute(standing_posting("?"), (invoice_id,)).fetchone() is not None:
                raise IntegrityRejected("state", f"invoice {invoice_id!r} is recognised already")
            _require_open_period(connection, period)
            entry_no = PREVIEW_ID if preview else f"JE-{new_ulid()}"
            lines = [("1191", gross, Decimal(0)), ("4101", Decimal(0), net)]
            if tax:
                lines.append(("2204", Decimal(0), tax))
            changes = _post_journal(
                connection, entry_no, case_id=case_id, period=period, reference_id=invoice_id, lines=lines
            )
            return {"document_type": "journal", "document_id": entry_no, "changes": changes}

        return execute("post_revenue_journal", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def publish_revenue_report(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        period: str,
        total_twd: Any,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Publish the revenue report of a period: one transaction inserts one ``published`` report whose total
        (the gateway's derived value) must equal the period's 4101 revenue, credits less debits (a reversal debits it).
        One published report per period; a second is rejected."""
        request = {"case_id": case_id, "period": period, "total_twd": str(total_twd)}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("period", period)
            total = Decimal(str(total_twd))
            if connection.execute(
                "SELECT 1 FROM revenue_reports WHERE period = ? AND status = 'published'", (period,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"period {period!r} has a published report already")
            booked = connection.execute(
                "SELECT COALESCE(SUM(credit - debit), 0) FROM gl_entries WHERE period = ? AND account_id = '4101'",
                (period,),
            ).fetchone()[0]
            if total != Decimal(str(booked)).quantize(Decimal("0.01")):
                raise IntegrityRejected("input", "total_twd must equal the period's revenue in the general ledger")
            clock = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
            published_at = clock[0] if clock is not None else connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            report_id = PREVIEW_ID if preview else f"RR-{new_ulid()}"
            connection.execute(
                "INSERT INTO revenue_reports (id, period, case_id, total_twd, status, published_at) "
                "VALUES (?, ?, ?, ?, 'published', ?)",
                (report_id, period, case_id, float(total), published_at),
            )
            row = _document(connection, "revenue_reports", report_id)
            return {
                "document_type": "revenue_report",
                "document_id": report_id,
                "changes": [{"table": "revenue_reports", "action": "insert", "row": row}],
            }

        return execute("publish_revenue_report", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def reverse_revenue_journal(
        self, idempotency_key: str, *, case_id: str, entry_no: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``post_revenue_journal``: the journal's lines again with debit and credit swapped, under
        ``REV-<entry_no>``, in the same period and under the period rule of any posting. An already reversed journal
        succeeds without a change; a journal that is not an invoice's is refused.
        """
        request = {"case_id": case_id, "entry_no": entry_no}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("entry_no", entry_no)
            journal = connection.execute(
                "SELECT case_id, period, reference_id FROM gl_entries WHERE entry_no = ?", (entry_no,)
            ).fetchone()
            if journal is None:
                raise IntegrityRejected("reference", f"journal {entry_no!r} does not exist")
            journal_case, period, invoice_id = journal
            if journal_case != case_id:
                raise IntegrityRejected("reference", f"{entry_no!r} belongs to another case")
            if connection.execute("SELECT 1 FROM invoices WHERE id = ?", (invoice_id,)).fetchone() is None:
                raise IntegrityRejected("reference", f"journal {entry_no!r} is not the revenue journal of an invoice")
            result = {"document_type": "journal", "document_id": entry_no}
            if _is_reversed(connection, entry_no):
                return {**result, "changes": []}
            _require_open_period(connection, period)
            changes = _reverse_journal(connection, entry_no, case_id=case_id, period=period, reference_id=invoice_id)
            return {**result, "changes": changes}

        return execute("reverse_revenue_journal", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def withdraw_revenue_report(
        self, idempotency_key: str, *, case_id: str, report_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``publish_revenue_report``: a published report becomes withdrawn (the row stays)."""
        return self._undo_status(
            "withdraw_revenue_report", idempotency_key, case_id, report_id, preview,
            table="revenue_reports", document_type="revenue_report", before="published", after="withdrawn",
        )

    def reopen_reconciliation(
        self, idempotency_key: str, *, case_id: str, reconciliation_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``close_reconciliation``: a closed reconciliation becomes reopened (the row stays)."""
        return self._undo_status(
            "reopen_reconciliation", idempotency_key, case_id, reconciliation_id, preview,
            table="reconciliations", document_type="reconciliation", before="closed", after="reopened",
        )

    def cancel_sales_order(
        self, idempotency_key: str, *, case_id: str, order_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_sales_order``: an open, credit-held order without later work becomes cancelled;
        an already cancelled one succeeds without a change."""
        return self._undo_order(
            "cancel_sales_order", idempotency_key, case_id, order_id, preview,
            column="status", before=("open", "credit_hold"), after=("cancelled", "credit_hold"),
        )

    def set_order_credit_status_hold(
        self, idempotency_key: str, *, case_id: str, order_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``set_order_credit_status``: a released open order without later work is credit-held again;
        one that is held already succeeds without a change."""
        return self._undo_order(
            "set_order_credit_status_hold", idempotency_key, case_id, order_id, preview,
            column="credit_status", before=("open", "released"), after=("open", "credit_hold"),
        )

    def _undo_order(
        self, operation: str, idempotency_key: str, case_id: str, order_id: str, preview: bool,
        *, column: str, before: tuple[str, str], after: tuple[str, str],
    ) -> dict[str, Any]:
        """One transaction moves an order from ``before`` to ``after``, both (status, credit status); ``column`` is the
        one that changes. Refused once stock is reserved, a production order is live or a shipment exists."""
        request = {"case_id": case_id, "order_id": order_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            state = _order_state(connection, case_id, order_id)
            result = {"document_type": "sales_order", "document_id": order_id}
            if state == after:
                return {**result, "changes": []}
            if state != before:
                raise IntegrityRejected(
                    "state", f"sales order {order_id!r} is {state[0]!r} with credit status {state[1]!r}, "
                    f"not {before[0]} and {before[1]}"
                )
            _require_no_follow_up(connection, order_id, "reservations", "production_orders", "shipments")
            value = after[0] if column == "status" else after[1]
            connection.execute(f"UPDATE sales_orders SET {column} = ? WHERE id = ?", (value, order_id))
            row_after = _document(connection, "sales_orders", order_id)
            return {**result, "changes": [{"table": "sales_orders", "action": "update", "row": row_after}]}

        return execute(operation, idempotency_key, request, apply, preview=preview, faults=self._faults)

    def release_reservation(
        self, idempotency_key: str, *, case_id: str, order_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``reserve_stock``: one transaction deletes every reservation of an open order that has not
        shipped and lowers ``inventory.reserved`` by the same quantities. The original write returns the order only,
        so all its reservations go; without one there is nothing to undo and it is refused, and so is an order with a
        completed production order, whose output is reserved for it."""
        request = {"case_id": case_id, "order_id": order_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            status, _ = _order_state(connection, case_id, order_id)
            if status != "open":
                raise IntegrityRejected("state", f"sales order {order_id!r} is {status!r}, not open")
            _require_no_follow_up(connection, order_id, "shipments")
            if connection.execute(
                "SELECT 1 FROM production_orders WHERE order_id = ? AND status = 'completed'", (order_id,)
            ).fetchone() is not None:  # its output is reserved for the order in the same rows (D66)
                raise IntegrityRejected("state", f"sales order {order_id!r} has a completed production order")
            held = connection.execute(
                "SELECT id, product_id, qty FROM reservations WHERE order_id = ? ORDER BY id", (order_id,)
            ).fetchall()
            if not held:
                raise IntegrityRejected("state", f"sales order {order_id!r} has no reservation")
            changes: list[dict[str, Any]] = []
            for reservation_id, product_id, qty in held:
                reserved = connection.execute(
                    "SELECT reserved FROM inventory WHERE product_id = ?", (product_id,)
                ).fetchone()
                left = Decimal(-1) if reserved is None else Decimal(str(reserved[0])) - Decimal(str(qty))
                if left < 0:
                    raise IntegrityRejected("inventory", f"less than {qty} of {product_id!r} is reserved in stock")
                connection.execute("DELETE FROM reservations WHERE id = ?", (reservation_id,))
                connection.execute("UPDATE inventory SET reserved = ? WHERE product_id = ?", (float(left), product_id))
                changes.append({
                    "table": "reservations", "action": "delete",
                    "row": {"id": reservation_id, "order_id": order_id, "product_id": product_id, "qty": qty},
                })
            return {"document_type": "sales_order", "document_id": order_id, "changes": changes}

        return execute("release_reservation", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def issue_credit_note(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``issue_invoice``: one transaction marks an issued invoice credited and sets its open amount
        to 0. Refused when anything was paid or its revenue journal stands. Issuing posted no journal, so none is
        reversed. An already credited invoice succeeds without a change."""
        request = {"case_id": case_id, "invoice_id": invoice_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            status, _, item_id, original, open_twd = _invoice_state(connection, case_id, invoice_id)
            result = {"document_type": "invoice", "document_id": invoice_id}
            if status == "credited":
                return {**result, "changes": []}
            if status != "issued":
                raise IntegrityRejected("state", f"invoice {invoice_id!r} is {status!r}, not issued")
            paid = connection.execute("SELECT 1 FROM payment_applications WHERE invoice_id = ?", (invoice_id,)).fetchone()
            if paid is not None or Decimal(str(open_twd)) != Decimal(str(original)):
                raise IntegrityRejected("state", f"invoice {invoice_id!r} has a payment applied")
            if connection.execute(standing_posting("?"), (invoice_id,)).fetchone() is not None:
                raise IntegrityRejected("state", f"the revenue of invoice {invoice_id!r} is recognised")
            connection.execute("UPDATE invoices SET status = 'credited' WHERE id = ?", (invoice_id,))
            connection.execute("UPDATE ar_items SET open_twd = 0 WHERE id = ?", (item_id,))
            return {**result, "changes": [
                {"table": "invoices", "action": "update", "row": _document(connection, "invoices", invoice_id)},
                {"table": "ar_items", "action": "update", "row": _document(connection, "ar_items", item_id)},
            ]}

        return execute("issue_credit_note", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def reverse_payment_application(
        self, idempotency_key: str, *, case_id: str, invoice_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``apply_payment``: one transaction deletes the invoice's payment application, gives its
        amount back to the AR item and the bank receipt, and posts the mirrored receipt journal in the same period
        (under the period rule of any posting). The original write returns the invoice only, so an invoice without
        exactly one application is refused, and so is an order whose reconciliation is closed."""
        request = {"case_id": case_id, "invoice_id": invoice_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _, order_id, item_id, original, open_twd = _invoice_state(connection, case_id, invoice_id)
            applications = connection.execute(
                "SELECT id, receipt_id, amount_twd, applied_at FROM payment_applications WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchall()
            if len(applications) != 1:
                raise IntegrityRejected(
                    "state", f"invoice {invoice_id!r} has {len(applications)} payment applications, not exactly one"
                )
            if connection.execute(
                "SELECT 1 FROM reconciliations WHERE order_id = ? AND status = 'closed'", (order_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"the reconciliation of order {order_id!r} is closed")
            application_id, receipt_id, applied, applied_at = applications[0]
            amount, period = Decimal(str(applied)), applied_at[:7]
            # The application names no journal. Journals of one receipt, case, period and amount book the same lines,
            # so whichever of them is still unreversed is the one to mirror.
            journals = [
                entry_no
                for (entry_no,) in connection.execute(
                    "SELECT entry_no FROM gl_entries WHERE reference_id = ? AND case_id = ? AND period = ? "
                    "AND account_id = '1191' AND ROUND(credit, 2) = ROUND(?, 2) ORDER BY rowid",
                    (receipt_id, case_id, period, applied),
                ).fetchall()
                if not _is_reversed(connection, entry_no)
            ]
            if not journals:
                raise IntegrityRejected("state", f"the receipt journal of invoice {invoice_id!r} cannot be found")
            _require_open_period(connection, period)
            receipt = connection.execute(
                "SELECT amount_twd, unapplied_twd FROM bank_receipts WHERE id = ?", (receipt_id,)
            ).fetchone()
            open_after, unapplied_after = Decimal(str(open_twd)) + amount, Decimal(str(receipt[1])) + amount
            if open_after > Decimal(str(original)) or unapplied_after > Decimal(str(receipt[0])):
                raise IntegrityRejected("state", f"returning {amount} exceeds invoice {invoice_id!r} or its receipt")
            connection.execute("DELETE FROM payment_applications WHERE id = ?", (application_id,))
            connection.execute("UPDATE ar_items SET open_twd = ? WHERE id = ?", (float(open_after), item_id))
            connection.execute(
                "UPDATE bank_receipts SET unapplied_twd = ? WHERE id = ?", (float(unapplied_after), receipt_id)
            )
            changes = [
                {"table": "payment_applications", "action": "delete",
                 "row": {"id": application_id, "receipt_id": receipt_id, "invoice_id": invoice_id, "amount_twd": applied}},
                {"table": "ar_items", "action": "update", "row": _document(connection, "ar_items", item_id)},
                {"table": "bank_receipts", "action": "update", "row": _document(connection, "bank_receipts", receipt_id)},
            ]
            journal = _reverse_journal(
                connection, journals[-1], case_id=case_id, period=period, reference_id=receipt_id
            )
            return {"document_type": "invoice", "document_id": invoice_id, "changes": changes + journal}

        return execute(
            "reverse_payment_application", idempotency_key, request, apply, preview=preview, faults=self._faults
        )

    def _undo_status(
        self, operation: str, idempotency_key: str, case_id: str, document_id: str, preview: bool,
        *, table: str, document_type: str, before: str, after: str,
    ) -> dict[str, Any]:
        """One transaction moves the document of the case from ``before`` to ``after``; ``after`` already is a no-op.
        ``table`` is a name written in this module, never a caller's value."""
        request = {"case_id": case_id, "document_id": document_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("document_id", document_id)
            row = connection.execute(f"SELECT status FROM {table} WHERE id = ?", (document_id,)).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"{document_type} {document_id!r} does not exist")
            _check_case(connection, table, document_id, case_id)
            result = {"document_type": document_type, "document_id": document_id}
            if row[0] == after:
                return {**result, "changes": []}
            if row[0] != before:
                raise IntegrityRejected("state", f"{document_type} {document_id!r} is {row[0]!r}, not {before}")
            connection.execute(f"UPDATE {table} SET status = ? WHERE id = ?", (after, document_id))
            row_after = _document(connection, table, document_id)
            return {**result, "changes": [{"table": table, "action": "update", "row": row_after}]}

        return execute(operation, idempotency_key, request, apply, preview=preview, faults=self._faults)

    def create_contract(
        self, idempotency_key: str, *, case_id: str, quote_id: str, customer_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Send the contract of an accepted quotation for signature (XAIOS-248); one live contract per quotation.

        The terms are the quotation's; ``customer_id`` is only compared with the quotation's customer.
        """
        request = {"case_id": case_id, "quote_id": quote_id, "customer_id": customer_id}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "quote_id", "customer_id"):
                _text(name, request[name])
            quote = _quotation(connection, quote_id)
            if quote is None:
                raise IntegrityRejected("reference", f"quotation {quote_id!r} does not exist")
            _check_case(connection, "quotations", quote_id, case_id)
            if quote["customer_id"] != customer_id:
                raise IntegrityRejected("reference", f"quotation {quote_id!r} belongs to another customer")
            if quote["status"] != "accepted":
                raise IntegrityRejected("state", f"quotation {quote_id!r} is {quote['status']!r}, not accepted")
            if connection.execute(
                "SELECT 1 FROM contracts WHERE quote_id = ? AND status <> 'cancelled'", (quote_id,)
            ).fetchone() is not None:
                raise IntegrityRejected("state", f"quotation {quote_id!r} has a contract already")
            contract_id = PREVIEW_ID if preview else f"CT-{new_ulid()}"
            connection.execute(
                "INSERT INTO contracts (id, case_id, quote_id, status) VALUES (?, ?, ?, 'sent_for_signature')",
                (contract_id, case_id, quote_id),
            )
            row = _document(connection, "contracts", contract_id)
            return {
                "document_type": "contract",
                "document_id": contract_id,
                "changes": [{"table": "contracts", "action": "insert", "row": row}],
            }

        return execute("create_contract", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def create_production_order(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        order_id: str,
        lines: list[dict[str, Any]],
        due_date: str,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Release a production order for the shortage of a released open sales order (XAIOS-248).

        The shortage (ordered minus reserved for this order minus shipped in ``released`` or ``delivered`` shipments, not below 0;
        D68) is computed inside the transaction; ``lines`` must equal it product by product, so a stale or wrong
        quantity is refused. One released order per sales order and product. Stock is not changed.
        """
        request = {"case_id": case_id, "order_id": order_id, "lines": lines, "due_date": due_date}

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("case_id", case_id)
            _text("order_id", order_id)
            try:
                # fromisoformat also reads "20270115" and "2027-W03-5"; only the YYYY-MM-DD form is stored.
                standard = date.fromisoformat(_text("due_date", due_date)).isoformat() == due_date
            except ValueError:
                standard = False
            if not standard:
                raise IntegrityRejected("input", f"due_date must be a date YYYY-MM-DD, got {due_date!r}")
            order = connection.execute(
                "SELECT credit_status, status, lines FROM sales_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise IntegrityRejected("reference", f"sales order {order_id!r} does not exist")
            _check_case(connection, "sales_orders", order_id, case_id)
            if order[1] != "open" or order[0] != "released":
                raise IntegrityRejected(
                    "state", f"sales order {order_id!r} is {order[1]!r} with credit status {order[0]!r}, not open and released"
                )
            _check_lines(connection, lines)
            wanted = quantities(lines)
            shortage = quantities(json.loads(order[2] or "[]"))
            for product_id, qty in connection.execute(
                "SELECT product_id, qty FROM reservations WHERE order_id = ?", (order_id,)
            ).fetchall():
                if product_id in shortage:
                    shortage[product_id] -= Decimal(str(qty))
            for product_id, qty in shipped_by_product(connection, order_id).items():
                if product_id in shortage:
                    shortage[product_id] -= qty
            shortage = {product_id: qty for product_id, qty in shortage.items() if qty > 0}
            if wanted != shortage:
                raise IntegrityRejected("quantity", f"the lines do not equal the shortage of sales order {order_id!r}")
            for (other,) in connection.execute(
                "SELECT lines FROM production_orders WHERE order_id = ? AND status = 'released'", (order_id,)
            ).fetchall():
                if wanted.keys() & quantities(json.loads(other)).keys():
                    raise IntegrityRejected("state", f"sales order {order_id!r} has a released production order already")
            production_id = PREVIEW_ID if preview else f"MO-{new_ulid()}"
            produced = [{"product_id": product_id, "qty": float(qty)} for product_id, qty in shortage.items()]
            connection.execute(
                "INSERT INTO production_orders (id, case_id, order_id, lines, due_date, status) "
                "VALUES (?, ?, ?, ?, ?, 'released')",
                (production_id, case_id, order_id, canonical_json(produced), due_date),
            )
            row = _document(connection, "production_orders", production_id)
            return {
                "document_type": "production_order",
                "document_id": production_id,
                "changes": [{"table": "production_orders", "action": "insert", "row": row}],
            }

        return execute("create_production_order", idempotency_key, request, apply, preview=preview, faults=self._faults)

    def cancel_contract(
        self, idempotency_key: str, *, contract_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_contract``.

        A contract sent for signature becomes cancelled; an already cancelled one succeeds without a
        change; a signed one is refused. Only ``status`` changes.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("contract_id", contract_id)
            before = connection.execute("SELECT status FROM contracts WHERE id = ?", (contract_id,)).fetchone()
            if before is None:
                raise IntegrityRejected("reference", f"contract {contract_id!r} does not exist")
            changes: list[dict[str, Any]] = []
            if before[0] != "cancelled":
                if before[0] != "sent_for_signature":
                    raise IntegrityRejected(
                        "state", f"contract {contract_id!r} is {before[0]!r} and cannot be cancelled"
                    )
                connection.execute("UPDATE contracts SET status = 'cancelled' WHERE id = ?", (contract_id,))
                row = _document(connection, "contracts", contract_id)
                changes.append({"table": "contracts", "action": "update", "row": row})
            return {"document_type": "contract", "document_id": contract_id, "changes": changes}

        return execute(
            "cancel_contract",
            idempotency_key,
            {"contract_id": contract_id},
            apply,
            preview=preview,
            faults=self._faults,
        )

    def cancel_production_order(
        self, idempotency_key: str, *, production_order_id: str, preview: bool = False
    ) -> dict[str, Any]:
        """Compensation of ``create_production_order``.

        A released production order becomes cancelled; an already cancelled one succeeds without a
        change; a completed one is refused. Only ``status`` changes; stock is not touched.
        """

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            _text("production_order_id", production_order_id)
            before = connection.execute(
                "SELECT status FROM production_orders WHERE id = ?", (production_order_id,)
            ).fetchone()
            if before is None:
                raise IntegrityRejected("reference", f"production order {production_order_id!r} does not exist")
            changes: list[dict[str, Any]] = []
            if before[0] != "cancelled":
                if before[0] != "released":
                    raise IntegrityRejected(
                        "state", f"production order {production_order_id!r} is {before[0]!r} and cannot be cancelled"
                    )
                connection.execute(
                    "UPDATE production_orders SET status = 'cancelled' WHERE id = ?", (production_order_id,)
                )
                row = _document(connection, "production_orders", production_order_id)
                changes.append({"table": "production_orders", "action": "update", "row": row})
            return {"document_type": "production_order", "document_id": production_order_id, "changes": changes}

        return execute(
            "cancel_production_order",
            idempotency_key,
            {"production_order_id": production_order_id},
            apply,
            preview=preview,
            faults=self._faults,
        )

    def outbox_send(
        self,
        idempotency_key: str,
        *,
        case_id: str,
        to_customer_id: str,
        template: str,
        variables: dict[str, Any],
        related_document_id: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Record a message as sent to the customer's master-data contact; nothing leaves the system."""
        request = {
            "case_id": case_id,
            "to_customer_id": to_customer_id,
            "template": template,
            "variables": variables,
            "related_document_id": related_document_id,
        }

        def apply(connection: sqlite3.Connection) -> dict[str, Any]:
            for name in ("case_id", "to_customer_id", "template"):
                _text(name, request[name])
            if not isinstance(variables, dict):
                raise IntegrityRejected("input", f"variables must be an object, got {variables!r}")
            if related_document_id is not None:
                _text("related_document_id", related_document_id)
            row = connection.execute(
                "SELECT contact_email FROM customers WHERE id = ?", (to_customer_id,)
            ).fetchone()
            if row is None:
                raise IntegrityRejected("reference", f"customer {to_customer_id!r} does not exist")
            if not isinstance(row[0], str) or not row[0].strip():
                raise IntegrityRejected("state", f"customer {to_customer_id!r} has no contact_email")
            if related_document_id is not None:
                related = None
                # The O2C steps send messages about quotations, contracts, orders, shipments and invoices
                # (docs/02-o2c-process.md); a contract carries its customer through the quotation (XAIOS-248),
                # shipments and invoices through the order (XAIOS-174).
                for query in (
                    "SELECT customer_id FROM quotations WHERE id = ?",
                    "SELECT q.customer_id FROM contracts c JOIN quotations q ON q.id = c.quote_id WHERE c.id = ?",
                    "SELECT customer_id FROM sales_orders WHERE id = ?",
                    "SELECT o.customer_id FROM shipments s JOIN sales_orders o ON o.id = s.order_id WHERE s.id = ?",
                    "SELECT o.customer_id FROM invoices i JOIN sales_orders o ON o.id = i.order_id WHERE i.id = ?",
                ):
                    related = connection.execute(query, (related_document_id,)).fetchone()
                    if related is not None:
                        break
                if related is None:
                    raise IntegrityRejected(
                        "reference", f"related document {related_document_id!r} does not exist"
                    )
                if related[0] != to_customer_id:
                    raise IntegrityRejected(
                        "reference", f"related document {related_document_id!r} belongs to another customer"
                    )
            message_id = PREVIEW_ID if preview else f"OB-{new_ulid()}"
            connection.execute(
                "INSERT INTO outbox (id, case_id, customer_id, recipient, template, content, "
                "related_document_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'sent')",
                (
                    message_id,
                    case_id,
                    to_customer_id,
                    row[0],
                    template,
                    canonical_json(variables),
                    related_document_id,
                ),
            )
            row_after = _document(connection, "outbox", message_id)
            return {
                "document_type": "outbox_message",
                "document_id": message_id,
                "changes": [{"table": "outbox", "action": "insert", "row": row_after}],
            }

        return execute("outbox_send", idempotency_key, request, apply, preview=preview, faults=self._faults)
