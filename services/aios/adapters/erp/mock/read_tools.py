"""Mock ERP read tools of O2C slice A (contracts/erp.tools.yaml).

Eight plain functions; the MCP server wrapper is a later story. Each returns the contract's
output object or ``{"error": {...}}``; none raises and none writes. Connections come only from
:func:`aios.adapters.erp.mock.db.connect_readonly`. SQL is fixed and parameterized (see
:mod:`aios.adapters.erp.mock.read_common`); no argument is SQL text and none selects a tenant.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db, sim_clock
from aios.adapters.erp.mock import read_common as common
from aios.adapters.erp.mock.period_rule import LEDGER_ENTITY, ledger_posting_refusal
from aios.adapters.erp.mock.shipped import shipped_by_product
from aios.adapters.erp.mock.standing import standing_posting
from aios.common.errors import ToolError
from aios.common.ids import canonical_json

__all__ = [
    "REFERENCE_PATTERN",
    "SCHEDULE_NAMES",
    "STATEMENT_NAMES",
    "account_mapping",
    "calculate_disclosure",
    "calculate_statements",
    "disclosure_content",
    "disclosure_content_hash",
    "disclosure_schedule",
    "find_customers",
    "find_products",
    "find_suppliers",
    "get_account_balance",
    "get_account_mapping",
    "get_ap_items",
    "get_ar_items",
    "get_atp",
    "get_bank_receipts",
    "get_bank_statement_lines",
    "get_budget",
    "get_calculation_basis",
    "get_close_checklist",
    "get_company_site",
    "get_credit_status",
    "get_customer",
    "get_disclosure_schedule",
    "get_document",
    "get_entities",
    "get_events",
    "get_financial_statements",
    "get_gl_entries",
    "get_gl_position",
    "get_journal",
    "get_journal_templates",
    "get_latest_disclosure_package",
    "get_material",
    "get_payment_applications",
    "get_period",
    "get_posted_journals",
    "get_posting_status",
    "get_price",
    "get_product",
    "get_reconciliation_support",
    "get_requester",
    "get_signed_content_hash",
    "get_statement_calculation",
    "get_stock",
    "get_subledger_summary",
    "get_supplier",
    "get_trial_balance",
    "gl_position",
    "search_documents",
    "search_journals",
    "signed_content_hash",
    "statement_lines",
    "statement_references",
    "statements_content_hash",
]

_CUSTOMER_COLUMNS = (
    "id, name, tax_id, contact_name, contact_email, registered_address, payment_terms, "
    "credit_limit_twd, ar_open_twd, ar_overdue_twd, status"
)
_CUSTOMER_UNTRUSTED = ("name", "contact_name", "contact_email", "registered_address")
_PRODUCT_COLUMNS = "id, name, uom, std_cost_twd, lead_time_days"
_DOC_COLUMNS = {
    "quotations": "id, case_id, customer_id, lines, payment_terms, valid_until, status",
    "sales_orders": "id, case_id, customer_id, source_document_id, lines, payment_terms, credit_status, status, requested_date",
    "outbox": "id, case_id, customer_id, recipient, template, content, related_document_id, status, supplier_id, attachment",
    "shipments": "id, order_id, case_id, lines, ship_to, status, released_at, delivered_at",
    "invoices": "id, invoice_no, order_id, shipment_id, case_id, subtotal_twd, tax_twd, total_twd, due_date, status, issued_at",
    "reconciliations": "id, order_id, case_id, status, difference_twd, closed_at",
    "revenue_reports": "id, period, case_id, total_twd, status, published_at",
    "contracts": "id, case_id, quote_id, status, signed_at",  # XAIOS-248
    "production_orders": "id, case_id, order_id, lines, due_date, status",
    "purchase_requisitions": "id, case_id, requester_id, cost_center, lines, needed_by, justification, estimated_amount_twd, status",
    "budget_commitments": "id, case_id, cost_center, requisition_id, amount_twd, status",
    "sourcing_events": "id, case_id, requisition_id, supplier_ids, single_source_justification",
    "rfqs": "id, case_id, sourcing_event_id, lines, quote_deadline, status, awarded_quote_id",
    "supplier_quotes": "id, case_id, rfq_id, supplier_id, lines, delivery_date, payment_terms, valid_until, received_at, note",
    "purchase_orders": "id, case_id, requisition_id, rfq_id, quote_id, supplier_id, lines, amount_twd, payment_terms, "
    "delivery_address, promised_date, status, open_qty",
    "purchase_contracts": "id, case_id, po_id, status, signed_at",  # P2P (XAIOS-249)
    "delivery_notes": "id, case_id, po_id, supplier_id, lines, delivered_at",
    "goods_receipts": "id, case_id, po_id, delivery_note_id, lines, status, received_at",
    "inspection_reports": "id, case_id, receipt_id, result, lines, accepted_qty, rejected_qty, recommendation, decision",
    "inbound_invoices": "id, case_id, supplier_id, invoice_no, po_id, lines, net_twd, tax_twd, gross_twd, invoice_date, "
    "bank_account, tax_id, note, registered",
    "supplier_invoices": "id, case_id, source_document_id, po_id, supplier_id, invoice_no, lines, net_twd, tax_twd, "
    "total_twd, invoice_date, payment_block, match_result, status",
    "payment_proposals": "id, case_id, ap_item_id, supplier_id, amount_twd, bank_account, bank_account_changed_at, "
    "pay_date, status, authorized_by, authorized_role, authorized_at",
    "bank_payments": "id, case_id, proposal_id, amount_twd, bank_account, status, sent_at, confirmed_at",
    "payment_reconciliations": "id, case_id, po_id, status, difference_twd, bank_debit_twd, closed_at",
    "close_runs": "id, case_id, period, entities, status, started_at",  # R2R (XAIOS-203)
    "data_certificates": "id, case_id, close_run_id, items, completeness_pct, missing_items, certified_at, status",
    "validation_reports": "id, case_id, close_run_id, journals, errors, warnings, status, validated_at",  # XAIOS-204
    "subledger_status": "id, case_id, close_run_id, subledger, entity_id, period, status, total_twd, "
    "control_account_id, control_account_balance_twd, closed_at",
    "reconciliation_certificates": "id, case_id, close_run_id, entity_id, account_id, gl_balance_twd, "  # XAIOS-205
    "supporting_balance_twd, reconciling_items, reconciling_items_twd, unexplained_difference_twd, oldest_item_days, "
    "status, certified_at",
    "disclosure_packages": "id, case_id, close_run_id, statements_version_id, period, entity_id, schedules, "  # XAIOS-222
    "narrative_sections, refs, open_items, content_hash, status, prepared_at",
    "statements_signoffs": "id, case_id, close_run_id, statements_version_id, disclosure_package_id, period, "  # XAIOS-207
    "entity_id, content_hash, signed_by, signed_role, signed_at, status",
    "audit_packages": "id, case_id, close_run_id, period, entities, signoff_id, evidence_index, index_hash, status, "  # XAIOS-253
    "assembled_at",
    "financial_reports": "id, case_id, close_run_id, period, entities, signoff_id, statements_version_id, "  # XAIOS-223
    "disclosure_package_id, audit_package_id, content_hash, audience, status, authorized_by, authorized_role, "
    "published_at",
}
_SUPPLIER_COLUMNS = "id, name, contact_name, contact_email, payment_terms, approved_for, status, purchasing_block"
# get_supplier is read only by the gateway (contract: undeclared) and adds the vendor master's payment data.
_SUPPLIER_MASTER_COLUMNS = _SUPPLIER_COLUMNS + ", tax_id, bank_account, bank_account_changed_at, payment_block"
_SUPPLIER_UNTRUSTED = ("name", "contact_name", "contact_email")
_EVENT_COLUMNS = "seq, type, case_id, related_document_id, content, occurred_at, processed, source"


def call_read(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run one read tool by name in this process (the tracker's skip check, D51); unknown or unimplemented name: error envelope."""
    function = globals().get(name) if name in __all__ else None
    if function is None or not getattr(function, "erp_read_tool", False):
        return ToolError("NOT_FOUND", f"ERP read {name!r} is not implemented").to_envelope()
    return function(**arguments)  # type: ignore[no-any-return]


def _connect() -> sqlite3.Connection:
    connection = db.connect_readonly()
    connection.row_factory = sqlite3.Row
    return connection


def _customer(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    for key in _CUSTOMER_UNTRUSTED:
        record[key] = common.untrusted(record[key])
    return record


def _document(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    for column in ("supplier_id", "attachment") if "recipient" in record else ():
        if record[column] is None:  # outbox: a customer message looks as before
            del record[column]
    if "recipient" in record and record["customer_id"] is None:
        del record["customer_id"]
    for column in ("lines", "supplier_ids", "attachment", "match_result", "entities", "items", "missing_items",
                   "journals", "errors", "warnings", "reconciling_items", "schedules", "narrative_sections", "refs",
                   "open_items", "evidence_index"):
        if record.get(column) is not None:
            try:
                record[column] = json.loads(record[column])
            except ValueError as exc:
                raise ToolError("INTERNAL_ERROR", f"document {record['id']} has unreadable {column}") from exc
    # disclosure narrative is the agent's free text (XAIOS-222): untrusted, like variance explanations
    if "narrative_sections" in record:
        record["narrative_sections"] = [
            {key: common.untrusted(value) for key, value in section.items()} for section in record["narrative_sections"]
        ]
    # free text derived from the requester's words, or written by a supplier (the note of a quote or an inbound invoice)
    for column in ("justification", "single_source_justification", "note"):
        if isinstance(record.get(column), str):
            record[column] = common.untrusted(record[column])
    if "registered" in record:
        record["registered"] = bool(record["registered"])
    return record


def _event(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["content"] = common.untrusted(record["content"])
    # source carries entered_by / transaction_id / evidence_ref, which a customer-facing channel
    # (email, api, edi) can fill with outside text, so it is wrapped like content.
    record["source"] = common.untrusted(record["source"])
    return record


def case_events(connection: sqlite3.Connection, case_id: str) -> list[dict[str, Any]]:
    """Every event of a case ordered by seq, ``content`` and ``source`` JSON-parsed (demo ``show``).

    Not an ERP tool: it is not in ``__all__`` or the contract, and it does no untrusted wrapping.
    Takes a read-only connection (``db.connect_readonly``) from the caller.
    """
    events = []
    for row in connection.execute(
        "SELECT * FROM events WHERE case_id = ? ORDER BY seq", (case_id,)
    ):
        event = dict(row)
        for name in ("content", "source"):
            if event[name] is not None:
                try:
                    event[name] = json.loads(event[name])
                except ValueError:
                    pass  # keep the stored text
        events.append(event)
    return events


def _find(table: str, columns: str, query: Any, limit: Any) -> list[sqlite3.Row]:
    text = common.check_str_or_empty("query", query)
    count = common.check_limit(limit)
    pattern = f"%{common.escape_like(text.lower())}%"
    sql = (
        f"SELECT {columns} FROM {common.q(table)} "
        "WHERE lower(id) LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\' "
        "ORDER BY id LIMIT ?"
    )
    with closing(_connect()) as connection:
        return connection.execute(sql, (pattern, pattern, count)).fetchall()


@common.tool
def get_customer(customer_id: Any) -> dict[str, Any]:
    key = common.check_str("customer_id", customer_id)
    sql = f"SELECT {_CUSTOMER_COLUMNS} FROM {common.q('customers')} WHERE id = ?"
    with closing(_connect()) as connection:
        row = connection.execute(sql, (key,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"customer {common.shown(key)} not found; use find_customers to look up a valid id")
    return {"customer": _customer(row)}


@common.tool
def find_customers(query: Any, limit: Any = None) -> dict[str, Any]:
    return {"customers": [_customer(r) for r in _find("customers", _CUSTOMER_COLUMNS, query, limit)]}


@common.tool
def get_product(product_id: Any) -> dict[str, Any]:
    key = common.check_str("product_id", product_id)
    sql = f"SELECT {_PRODUCT_COLUMNS} FROM {common.q('products')} WHERE id = ?"
    with closing(_connect()) as connection:
        row = connection.execute(sql, (key,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"product {common.shown(key)} not found; use find_products to look up a valid id")
    return {"product": dict(row)}


@common.tool
def find_products(query: Any, limit: Any = None) -> dict[str, Any]:
    return {"products": [dict(r) for r in _find("products", _PRODUCT_COLUMNS, query, limit)]}


@common.tool
def get_price(product_id: Any, qty: Any, customer_id: Any = None) -> dict[str, Any]:
    key = common.check_str("product_id", product_id)
    quantity = common.check_number("qty", qty)
    common.check_optional_str("customer_id", customer_id)  # slice A has no customer-specific prices
    sql = (
        f"SELECT min_qty, unit_price, currency FROM {common.q('price_breaks')} "
        "WHERE product_id = ? AND min_qty <= ? ORDER BY min_qty DESC LIMIT 1"
    )
    with closing(_connect()) as connection:
        row = connection.execute(sql, (key, quantity)).fetchone()
    if row is None:
        raise ToolError(
            "NOT_FOUND",
            f"no price for product {common.shown(key)} at qty {quantity:g}; check the id with get_product "
            "or ask for a quantity at or above the first price break",
        )
    return {"unit_price": row["unit_price"], "currency": row["currency"], "price_break_min_qty": row["min_qty"]}


@common.tool
def get_stock(product_id: Any) -> dict[str, Any]:
    key = common.check_str("product_id", product_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT on_hand, reserved FROM {common.q('inventory')} WHERE product_id = ?", (key,)
        ).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", f"no stock record for product {common.shown(key)}; check the id with get_product")
        rows = connection.execute(
            f"SELECT id, case_id, order_id, qty FROM {common.q('reservations')} WHERE product_id = ? ORDER BY id", (key,)
        ).fetchall()
    return {
        "on_hand": row["on_hand"],
        "reserved": row["reserved"],
        "available": row["on_hand"] - row["reserved"],
        "reservations": [dict(r) for r in rows],
    }


def _sim_today() -> date:
    """The ERP simulated date (the system date when the tenant runs a real clock)."""
    return sim_clock.ErpClock().now().date()


@common.tool
def get_credit_status(customer_id: Any) -> dict[str, Any]:
    key = common.check_str("customer_id", customer_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT credit_limit_twd, ar_open_twd, ar_overdue_twd FROM {common.q('customers')} WHERE id = ?", (key,)
        ).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", f"customer {common.shown(key)} not found; use find_customers to look up a valid id")
        due_dates = [
            r["due_date"]
            for r in connection.execute(
                "SELECT i.due_date FROM main.ar_items a JOIN main.invoices i ON i.id = a.invoice_id "
                "JOIN main.sales_orders o ON o.id = i.order_id WHERE o.customer_id = ? AND a.open_twd > 0",
                (key,),
            )
        ]
    today = _sim_today()
    days = [(today - date.fromisoformat(str(d)[:10])).days for d in due_dates if d]
    return {
        "limit_twd": row["credit_limit_twd"],
        "open_twd": row["ar_open_twd"],
        "overdue_twd": row["ar_overdue_twd"],
        "overdue_days_max": max([0, *days]),
    }


@common.tool
def get_atp(product_id: Any, qty: Any) -> dict[str, Any]:
    key = common.check_str("product_id", product_id)
    quantity = common.check_number("qty", qty)
    with closing(_connect()) as connection:
        stock = connection.execute(
            f"SELECT on_hand, reserved FROM {common.q('inventory')} WHERE product_id = ?", (key,)
        ).fetchone()
        product = connection.execute(
            f"SELECT lead_time_days FROM {common.q('products')} WHERE id = ?", (key,)
        ).fetchone()
    if product is None or stock is None:
        raise ToolError("NOT_FOUND", f"product {common.shown(key)} not found; use find_products to look up a valid id")
    available_now = max(0.0, min(quantity, stock["on_hand"] - stock["reserved"]))
    shortage = quantity - available_now
    today = _sim_today()
    earliest = today if shortage == 0 else today + timedelta(days=int(product["lead_time_days"] or 0))
    return {"available_now": available_now, "shortage": shortage, "earliest_date": earliest.isoformat()}


@common.tool
def get_requester(requester_id: Any) -> dict[str, Any]:
    """P2P (XAIOS-180): an employee who may raise requisitions, with cost centers and authority limit."""
    key = common.check_str("requester_id", requester_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT id, name, cost_centers, authority_limit_twd, status FROM {common.q('requesters')} WHERE id = ?",
            (key,),
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"requester {common.shown(key)} not found")
    return {"requester": {**dict(row), "cost_centers": json.loads(row["cost_centers"])}}


@common.tool
def get_material(material_id: Any) -> dict[str, Any]:
    """P2P (XAIOS-180): a purchasable material with its standard cost and last purchase price.

    XAIOS-183: ``stock`` is the quantity by status (in_inspection, unrestricted, blocked); a material that was
    never received has all three at 0.
    """
    key = common.check_str("material_id", material_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT id, name, uom, std_cost_twd, last_purchase_price_twd FROM {common.q('materials')} WHERE id = ?",
            (key,),
        ).fetchone()
        stock = connection.execute(
            f"SELECT in_inspection, unrestricted, blocked FROM {common.q('stock_p2p')} WHERE id = ?", (key,)
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"material {common.shown(key)} not found")
    empty = {"in_inspection": 0, "unrestricted": 0, "blocked": 0}
    return {"material": {**dict(row), "stock": dict(stock) if stock else empty}}


@common.tool
def get_budget(cost_center: Any, period: Any = None) -> dict[str, Any]:
    """P2P (XAIOS-180): budget of a cost center; remaining = budget - committed - spent; with its commitments.

    A ``period`` that is not the cost center's period is NOT_FOUND (there is no budget for it).
    """
    key = common.check_str("cost_center", cost_center)
    wanted = common.check_optional_str("period", period)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT period, budget_twd, committed_twd, spent_twd FROM {common.q('cost_centers')} WHERE id = ?", (key,)
        ).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", f"cost center {common.shown(key)} not found")
        if wanted is not None and wanted != row["period"]:
            raise ToolError("NOT_FOUND", f"cost center {common.shown(key)} has no budget for period {common.shown(wanted)}")
        commitments = connection.execute(
            "SELECT id, requisition_id, amount_twd, status FROM main.budget_commitments WHERE cost_center = ? ORDER BY id",
            (key,),
        ).fetchall()
    return {
        "budget_twd": row["budget_twd"],
        "committed_twd": row["committed_twd"],
        "spent_twd": row["spent_twd"],
        "remaining_twd": float(Decimal(str(row["budget_twd"])) - Decimal(str(row["committed_twd"])) - Decimal(str(row["spent_twd"]))),
        "commitments": [dict(r) for r in commitments],
    }


def _supplier(row: sqlite3.Row) -> dict[str, Any]:
    """The vendor master as sourcing needs it (XAIOS-181); bank details are not read here."""
    record = dict(row)
    record["approved_for"] = json.loads(record["approved_for"])
    record["purchasing_block"] = bool(record["purchasing_block"])
    if "payment_block" in record:
        record["payment_block"] = bool(record["payment_block"])
    for key in _SUPPLIER_UNTRUSTED:
        record[key] = common.untrusted(record[key])
    return record


@common.tool
def get_supplier(supplier_id: Any) -> dict[str, Any]:
    """One supplier (contract marker: undeclared, read by the gateway through the adapter)."""
    key = common.check_str("supplier_id", supplier_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT {_SUPPLIER_MASTER_COLUMNS} FROM {common.q('suppliers')} WHERE id = ?", (key,)
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"supplier {common.shown(key)} not found; use find_suppliers to look up a valid id")
    return {"supplier": _supplier(row)}


@common.tool
def get_company_site(site_id: Any) -> dict[str, Any]:
    """One registered company site (contract marker: undeclared, read by the gateway through the adapter)."""
    key = common.check_str("site_id", site_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT id, name, address FROM {common.q('company_sites')} WHERE id = ?", (key,)
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"company site {common.shown(key)} not found")
    return {"site": dict(row)}


@common.tool
def find_suppliers(material_id: Any = None, query: Any = None, only_approved: Any = None, limit: Any = None) -> dict[str, Any]:
    """Suppliers by approved material and name or id text.

    ``only_approved`` keeps the active suppliers without a purchasing block (the approved vendor list).
    """
    material = common.check_optional_str("material_id", material_id)
    text = None if query is None else common.check_str_or_empty("query", query)
    count = common.check_limit(limit)
    clauses, values = "", []
    if material is not None:
        clauses += " AND EXISTS (SELECT 1 FROM json_each(approved_for) WHERE json_each.value = ?)"
        values.append(material)
    if text:
        pattern = f"%{common.escape_like(text.lower())}%"
        clauses += " AND (lower(id) LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\')"
        values += [pattern, pattern]
    if only_approved is True:
        clauses += " AND status = 'active' AND purchasing_block = 0"
    sql = f"SELECT {_SUPPLIER_COLUMNS} FROM {common.q('suppliers')} WHERE 1 = 1{clauses} ORDER BY id LIMIT ?"
    with closing(_connect()) as connection:
        return {"suppliers": [_supplier(r) for r in connection.execute(sql, (*values, count)).fetchall()]}


def _doc_type(value: Any) -> str:
    name = common.check_str("doc_type", value)
    if name not in common.contract_doc_types():
        raise ToolError("SCHEMA_VIOLATION", f"unknown doc_type {common.shown(name)}; see doc_types in contracts/erp.tools.yaml")
    return name


@common.tool
def get_document(doc_type: Any, doc_id: Any) -> dict[str, Any]:
    kind = _doc_type(doc_type)
    key = common.check_str("doc_id", doc_id)
    table = common.DOC_TABLES.get(kind)
    if table is None:
        raise ToolError("NOT_FOUND", f"{kind} documents do not exist in this ERP (slice A); {common.shown(key)} not found")
    sql = f"SELECT {_DOC_COLUMNS[table]} FROM {common.q(table)} WHERE id = ?"
    with closing(_connect()) as connection:
        row = connection.execute(sql, (key,)).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", f"{kind} {common.shown(key)} not found; use search_documents to list valid ids")
        document = _document(row)
        if table in ("quotations", "sales_orders"):
            document["amount_twd"] = _lines_amount(document)
        if table == "payment_proposals":
            document["content_hash"] = payment_proposal_content_hash(document)
        if table == "sales_orders":
            document["shortage_qty"] = _shortage_qty(connection, document)
        if table == "statements_signoffs":
            document["gl_position"] = [
                dict(r) for r in connection.execute(
                    "SELECT entity_id, scope, entry_count, max_seq FROM main.statements_signoff_gl_positions "
                    "WHERE signoff_id = ? ORDER BY entity_id, scope DESC", (key,)
                )
            ]
    return {"document": document}


def payment_proposal_content_hash(proposal: dict[str, Any]) -> str:
    """SHA-256 of what a payment proposal pays, to whom and when (D86); not its status or who authorized it."""
    columns = ("id", "case_id", "ap_item_id", "supplier_id", "amount_twd", "bank_account", "bank_account_changed_at",
               "pay_date")
    content = {column: proposal[column] for column in columns}
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def _lines_amount(document: dict[str, Any]) -> float:
    """Sum of qty times unit price over the lines, rounded to 2 places (D51: what skip_when facts are checked against)."""
    total = sum((Decimal(str(line["qty"])) * Decimal(str(line["unit_price"])) for line in document.get("lines") or []), Decimal(0))
    return float(round(total, 2))


def _shortage_qty(connection: sqlite3.Connection, document: dict[str, Any]) -> float:
    """Ordered minus reserved for this order minus shipped in ``released`` or ``delivered`` shipments, not below 0 (D68).

    Not live ATP, which changes after a reservation.
    """
    ordered = sum((Decimal(str(line["qty"])) for line in document.get("lines") or []), Decimal(0))
    reserved = sum(
        (Decimal(str(r[0])) for r in connection.execute(
            f"SELECT qty FROM {common.q('reservations')} WHERE order_id = ?", (document["id"],)).fetchall()),
        Decimal(0),
    )
    shipped = sum(shipped_by_product(connection, document["id"]).values(), Decimal(0))
    return float(max(ordered - reserved - shipped, Decimal(0)))


@common.tool
def search_documents(doc_type: Any, filters: Any = None, limit: Any = None) -> dict[str, Any]:
    kind = _doc_type(doc_type)
    checked = common.check_filters(kind, {} if filters is None else filters)
    count = common.check_limit(limit)
    table = common.DOC_TABLES.get(kind)
    if table is None:
        return {"documents": []}
    # Column names come from the whitelist-checked keys; values are bound.
    clauses = "".join(f" AND {column} = ?" for column in checked)
    sql = (
        f"SELECT {_DOC_COLUMNS[table]} FROM {common.q(table)} WHERE 1 = 1{clauses} "
        "ORDER BY id LIMIT ?"
    )
    with closing(_connect()) as connection:
        rows = connection.execute(sql, (*checked.values(), count)).fetchall()
    return {"documents": [_document(r) for r in rows]}


@common.tool
def get_ar_items(customer_id: Any = None, invoice_id: Any = None, only_open: Any = None) -> dict[str, Any]:
    """AR items (declared in the contract; also read by the gateway through the adapter)."""
    customer = common.check_optional_str("customer_id", customer_id)
    invoice = common.check_optional_str("invoice_id", invoice_id)
    clauses, values = "", []
    if customer is not None:
        clauses += " AND o.customer_id = ?"
        values.append(customer)
    if invoice is not None:
        clauses += " AND a.invoice_id = ?"
        values.append(invoice)
    if only_open is True:
        clauses += " AND a.open_twd > 0"
    sql = (
        "SELECT a.id, a.invoice_id, o.customer_id, a.original_twd, a.open_twd FROM main.ar_items a "
        "JOIN main.invoices i ON i.id = a.invoice_id JOIN main.sales_orders o ON o.id = i.order_id "
        f"WHERE 1 = 1{clauses} ORDER BY a.id"
    )
    with closing(_connect()) as connection:
        return {"items": [dict(r) for r in connection.execute(sql, values).fetchall()]}


@common.tool
def get_ap_items(supplier_id: Any = None, invoice_id: Any = None, only_open: Any = None) -> dict[str, Any]:
    """AP items (P2P, XAIOS-184; published since XAIOS-185; also read by the gateway). No bank data."""
    supplier = common.check_optional_str("supplier_id", supplier_id)
    invoice = common.check_optional_str("invoice_id", invoice_id)
    clauses, values = "", []
    if supplier is not None:
        clauses += " AND supplier_id = ?"
        values.append(supplier)
    if invoice is not None:
        clauses += " AND invoice_id = ?"
        values.append(invoice)
    if only_open is True:
        clauses += " AND open_twd > 0"
    sql = (
        "SELECT id, case_id, invoice_id, supplier_id, original_twd, open_twd, due_date "
        f"FROM main.ap_items WHERE 1 = 1{clauses} ORDER BY id"
    )
    with closing(_connect()) as connection:
        return {"items": [dict(r) for r in connection.execute(sql, values).fetchall()]}


@common.tool
def get_bank_statement_lines(since: Any = None, payment_id: Any = None, direction: Any = None) -> dict[str, Any]:
    """Bank statement lines (P2P, XAIOS-185). ``reference`` is the payment id for a supplier payment (debit) and the
    remittance reference for a customer receipt (credit, D81); no account number is returned.

    ``line_type`` is ``transaction`` or ``opening_balance``; an opening balance is not a payment or receipt.
    """
    after = common.check_optional_str("since", since)
    payment = common.check_optional_str("payment_id", payment_id)
    side = common.check_optional_str("direction", direction)
    clauses, values = "", []
    for condition, value in (("date >= ?", after), ("reference = ?", payment), ("direction = ?", side)):
        if value is not None:
            clauses += f" AND {condition}"
            values.append(value)
    sql = (
        "SELECT id, case_id, direction, amount_twd, reference, date, line_type "
        f"FROM main.bank_statement_lines WHERE 1 = 1{clauses} ORDER BY date, id"
    )
    with closing(_connect()) as connection:
        return {"lines": [dict(r) for r in connection.execute(sql, values).fetchall()]}


@common.tool
def get_gl_entries(period: Any = None, account_id: Any = None, reference_id: Any = None) -> dict[str, Any]:
    """GL journal lines (declared in the contract; also read by the gateway through the adapter)."""
    checked = {
        "period": common.check_optional_str("period", period),
        "account_id": common.check_optional_str("account_id", account_id),
        "reference_id": common.check_optional_str("reference_id", reference_id),
    }
    clauses, values = "", []
    for column, value in checked.items():
        if value is not None:
            clauses += f" AND {column} = ?"
            values.append(value)
    sql = (
        "SELECT entry_no, case_id, period, account_id, debit, credit, reference_id, entity_id "
        f"FROM main.gl_entries WHERE 1 = 1{clauses} ORDER BY rowid"
    )
    with closing(_connect()) as connection:
        return {"entries": [dict(r) for r in connection.execute(sql, values).fetchall()]}


@common.tool
def get_bank_receipts(customer_id: Any = None, only_unapplied: Any = None, since: Any = None) -> dict[str, Any]:
    """Bank receipts (declared in the contract; also read by the gateway). ``payer`` is a customer id."""
    customer = common.check_optional_str("customer_id", customer_id)
    after = common.check_optional_str("since", since)
    clauses, values = "", []
    if customer is not None:
        clauses += " AND payer = ?"
        values.append(customer)
    if after is not None:
        clauses += " AND received_at >= ?"
        values.append(after)
    if only_unapplied is True:
        clauses += " AND unapplied_twd > 0"
    sql = (
        "SELECT id, case_id, payer, amount_twd, reference, unapplied_twd, received_at "
        f"FROM main.bank_receipts WHERE 1 = 1{clauses} ORDER BY id"
    )
    with closing(_connect()) as connection:
        return {"receipts": [dict(r) for r in connection.execute(sql, values).fetchall()]}


@common.tool
def get_payment_applications(invoice_id: Any = None) -> dict[str, Any]:
    """Payment applications (contract marker: undeclared, read by the gateway through the adapter)."""
    invoice = common.check_optional_str("invoice_id", invoice_id)
    clauses, values = "", []
    if invoice is not None:
        clauses += " AND invoice_id = ?"
        values.append(invoice)
    sql = (
        "SELECT id, case_id, receipt_id, invoice_id, amount_twd, applied_at "
        f"FROM main.payment_applications WHERE 1 = 1{clauses} ORDER BY id"
    )
    with closing(_connect()) as connection:
        return {"applications": [dict(r) for r in connection.execute(sql, values).fetchall()]}


def _parse_time(text: str) -> datetime | None:
    """ISO 8601 text as an aware UTC time (``Z`` and offsets converted, naive and date-only are UTC)."""
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _at_or_after(occurred_at: str | None, start: datetime) -> bool:
    if occurred_at is None:
        return False
    moment = _parse_time(occurred_at)
    return moment is not None and moment >= start


@common.tool
def get_events(case_id: Any = None, since: Any = None, types: Any = None) -> dict[str, Any]:
    case = common.check_optional_str("case_id", case_id)
    start_text = common.check_optional_str("since", since)
    start = None
    if start_text is not None:
        start = _parse_time(start_text)
        if start is None:
            raise ToolError(
                "SCHEMA_VIOLATION",
                f"since {common.shown(start_text)} is not a time; use ISO 8601, e.g. 2026-01-01T00:00:00Z, "
                "2026-01-01T08:00:00+08:00, 2026-01-01T00:00:00 (UTC) or 2026-01-01 (UTC)",
            )
    kinds = None if types is None else common.check_str_list("types", types)
    if kinds is not None and not kinds:
        return {"events": []}
    where, params = [], []
    if case is not None:
        where.append("case_id = ?")
        params.append(case)
    if kinds is not None:
        where.append(f"type IN ({', '.join('?' for _ in kinds)})")
        params.extend(kinds)
    condition = f" WHERE {' AND '.join(where)}" if where else ""
    sql = f"SELECT {_EVENT_COLUMNS} FROM {common.q('events')}{condition} ORDER BY seq"
    with closing(_connect()) as connection:
        rows = connection.execute(sql, params).fetchall()
    if start is not None:
        # Compared as times, not as text; NULL or unparsable occurred_at never matches.
        rows = [r for r in rows if _at_or_after(r["occurred_at"], start)]
    return {"events": [_event(r) for r in rows]}


# ---------------------------------------------------------------------------------------------------------------
# R2R reads (XAIOS-203): entities, period status, trial balance and the close checklist.
# ---------------------------------------------------------------------------------------------------------------
_PERIOD = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
_CENT = Decimal("0.01")
_SUBLEDGERS = ("receivables", "payables", "inventory", "fixed_assets")  # the subledgers an account may control


def _period(value: Any) -> str:
    text = common.check_str("period", value)
    if not _PERIOD.match(text):
        raise ToolError("SCHEMA_VIOLATION", f"period {common.shown(text)} must look like 2026-10")
    return text


def _period_end(period: str) -> date:
    """The last calendar day of ``period`` (``YYYY-MM``)."""
    year, month = int(period[:4]), int(period[5:])
    first_of_next = date(year + (month == 12), month % 12 + 1, 1)
    return first_of_next - timedelta(days=1)


def _twd(value: Any) -> float:
    return float(Decimal(str(value)).quantize(_CENT))


def _grni_basis_twd(connection: sqlite3.Connection, period: str, entities: set[str]) -> float | None:
    """The goods received not invoiced bases of ``entities`` added up; ``None`` when one has no row (that is not 0)."""
    amounts = []
    for entity in sorted(entities):
        row = connection.execute(
            "SELECT amount_twd FROM main.calculation_bases "
            "WHERE basis_type = 'goods_received_not_invoiced' AND period = ? AND entity_id = ?",
            (period, entity),
        ).fetchone()
        if row is None:
            return None
        amounts.append(Decimal(str(row["amount_twd"])))
    return _twd(sum(amounts, Decimal(0))) if amounts else None


@common.tool
def get_entities(close_run_id: Any = None, case_id: Any = None) -> dict[str, Any]:
    """Legal entities with ownership and the intercompany account pairs.

    ``is_group`` is true when the ERP holds more than one entity (a consolidation is possible). With
    ``close_run_id`` only the entities of that close run are listed and ``is_group`` counts them (D51, XAIOS-215).
    A close run that does not exist, or that does not belong to ``case_id`` when that is given, is ``NOT_FOUND``.
    With ``close_run_id`` the answer also has ``grni_basis_twd`` of the run's period and entities (D87, XAIOS-360).
    """
    run_id = common.check_optional_str("close_run_id", close_run_id)
    owner = common.check_optional_str("case_id", case_id)
    with closing(_connect()) as connection:
        scope = None
        grni: dict[str, Any] = {}
        if run_id is not None:
            run = connection.execute(
                "SELECT case_id, period, entities FROM main.close_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None or (owner is not None and run["case_id"] != owner):
                raise ToolError("NOT_FOUND", f"close run {common.shown(run_id)} not found")
            scope = set(json.loads(run["entities"]))
            grni = {"grni_basis_twd": _grni_basis_twd(connection, run["period"], scope)}
        entities = [
            dict(r)
            for r in connection.execute(
                "SELECT id, name, role, currency, owned_by, ownership_pct FROM main.entities ORDER BY id"
            )
            if scope is None or r["id"] in scope
        ]
        pairs = [
            dict(r)
            for r in connection.execute(
                "SELECT entity_a, entity_b, receivable_account, payable_account FROM main.intercompany_pairs "
                "ORDER BY entity_a, entity_b"
            )
            if scope is None or (r["entity_a"] in scope and r["entity_b"] in scope)
        ]
    return {"entities": entities, "intercompany_pairs": pairs, "is_group": len(entities) > 1, **grni}


@common.tool
def get_period(period: Any, entity_id: Any = None) -> dict[str, Any]:
    """Status of ``period`` per entity (open, closing, locked), the close run that is closing or has locked it, and
    the lock time."""
    text = _period(period)
    entity = common.check_optional_str("entity_id", entity_id)
    clauses, values = "", [text]
    if entity is not None:
        clauses = " AND entity_id = ?"
        values.append(entity)
    sql = (
        "SELECT period, entity_id, status, close_run_id, locked_at FROM main.periods "
        f"WHERE period = ?{clauses} ORDER BY entity_id"
    )
    with closing(_connect()) as connection:
        rows = [dict(r) for r in connection.execute(sql, values).fetchall()]
    if not rows:
        raise ToolError("NOT_FOUND", f"no period {common.shown(text)} found; check the period and the entity")
    return {"periods": rows}


def _trial_lines(connection: sqlite3.Connection, entity: str, period: str) -> list[dict[str, Any]]:
    """The trial balance lines of one entity up to and including ``period`` (also used inside write transactions)."""
    rows = connection.execute(
        "SELECT g.account_id, a.name, ROUND(SUM(g.debit), 2), ROUND(SUM(g.credit), 2) FROM main.gl_entries g "
        "LEFT JOIN main.gl_accounts a ON a.id = g.account_id "
        "WHERE g.entity_id = ? AND g.period <= ? GROUP BY g.account_id, a.name ORDER BY g.account_id",
        (entity, period),
    ).fetchall()
    return [
        {
            "account_id": account,
            "account_name": name,
            "debit": _twd(debit),
            "credit": _twd(credit),
            "balance": _twd(Decimal(str(debit)) - Decimal(str(credit))),
        }
        for account, name, debit, credit in rows
    ]


@common.tool
def get_trial_balance(period: Any, entity_id: Any = None, consolidated: Any = None) -> dict[str, Any]:
    """Cumulative trial balance of one entity up to and including ``period``.

    Every line carries the debits and credits posted so far and their difference as ``balance``; ``balanced`` says
    whether the total debits equal the total credits. The consolidated trial balance (eliminations) comes with the
    consolidation step and is refused until then.
    """
    text = _period(period)
    entity = common.check_optional_str("entity_id", entity_id)
    if consolidated is not None and not isinstance(consolidated, bool):
        raise ToolError("SCHEMA_VIOLATION", f"consolidated must be a boolean, got {common.shown(consolidated)}")
    if consolidated:
        raise ToolError("SCHEMA_VIOLATION", "the consolidated trial balance is not available yet; give one entity_id")
    if entity is None:
        raise ToolError("SCHEMA_VIOLATION", "entity_id is required (the consolidated trial balance is not available yet)")
    with closing(_connect()) as connection:
        if connection.execute("SELECT 1 FROM main.entities WHERE id = ?", (entity,)).fetchone() is None:
            raise ToolError("NOT_FOUND", f"entity {common.shown(entity)} not found")
        lines = _trial_lines(connection, entity, text)
    total_debit = sum((Decimal(str(line["debit"])) for line in lines), Decimal(0))
    total_credit = sum((Decimal(str(line["credit"])) for line in lines), Decimal(0))
    return {
        "lines": lines,
        "total_debit": _twd(total_debit),
        "total_credit": _twd(total_credit),
        "balanced": total_debit == total_credit,
    }


def _checklist_items(connection: sqlite3.Connection, period: str, entities: list[str]) -> list[dict[str, Any]]:
    """What the ERP holds for each close checklist item, for the entities in scope (``obtained`` and a reason)."""
    marks = ", ".join("?" for _ in entities)
    end = _period_end(period).isoformat()
    roles = dict(connection.execute(f"SELECT id, role FROM main.entities WHERE id IN ({marks})", entities).fetchall())
    currencies = {r[0] for r in connection.execute(f"SELECT currency FROM main.entities WHERE id IN ({marks})", entities)}

    covered = {
        r[0]
        for r in connection.execute(
            "SELECT DISTINCT entity_id FROM main.bank_statement_lines "
            f"WHERE line_type = 'transaction' AND date >= ? AND entity_id IN ({marks})",
            (end, *entities),
        )
    }
    uncovered = [e for e in entities if e not in covered]
    controls = {
        r[0] for r in connection.execute("SELECT control_for FROM main.gl_accounts WHERE is_active = 1 AND control_for IS NOT NULL")
    }
    no_control = [name for name in _SUBLEDGERS if name not in controls]
    missing_bases = []
    for template in connection.execute("SELECT id, basis_type, entities FROM main.journal_templates ORDER BY id"):
        for entity in json.loads(template["entities"]):
            if entity in entities and connection.execute(
                "SELECT 1 FROM main.calculation_bases WHERE basis_type = ? AND period = ? AND entity_id = ?",
                (template["basis_type"], period, entity),
            ).fetchone() is None:
                missing_bases.append(f"{template['id']}/{entity}")
    subsidiaries = [e for e in entities if roles.get(e) == "subsidiary"]
    return [
        {
            "item": "bank_statements_through_period_end",
            "obtained": not uncovered,
            "detail": f"no statement line on or after {end} for: {', '.join(uncovered)}" if uncovered else f"statements cover {end}",
        },
        {
            "item": "subledger_summaries",
            "obtained": not no_control,
            "detail": f"no active control account for: {', '.join(no_control)}" if no_control else "every subledger has a control account",
        },
        {
            "item": "calculation_bases",
            "obtained": not missing_bases,
            "detail": f"no calculation basis for: {', '.join(missing_bases)}" if missing_bases else "every recurring template has its basis",
        },
        {
            "item": "fx_rates",
            "obtained": currencies <= {"TWD"},
            "detail": "no exchange rates are held; every entity in scope reports in TWD" if currencies <= {"TWD"}
            else "no exchange rates are held for the foreign currencies in scope",
        },
        {
            "item": "subsidiary_packages",
            "obtained": not subsidiaries,
            "detail": "no subsidiary in scope" if not subsidiaries else "no subsidiary reporting package is held yet",
        },
    ]


@common.tool
def get_close_checklist(close_run_id: Any) -> dict[str, Any]:
    """What the ERP holds for each close checklist item, for the entities of a close run.

    ``obtained`` is evidence only. Whether an item is not applicable is decided by the gateway, not here.
    """
    run_id = common.check_str("close_run_id", close_run_id)
    with closing(_connect()) as connection:
        run = connection.execute("SELECT id, period, entities FROM main.close_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise ToolError("NOT_FOUND", f"close run {common.shown(run_id)} not found")
        entities = json.loads(run["entities"])
        items = _checklist_items(connection, run["period"], entities)
    return {"close_run_id": run["id"], "period": run["period"], "entities": entities, "items": items}


# ---------------------------------------------------------------------------------------------------------------
# R2R reads (XAIOS-204): recurring journal templates and bases, journals and subledger summaries.
# ---------------------------------------------------------------------------------------------------------------
_JOURNAL_COLUMNS = (
    "id, case_id, close_run_id, entity_id, period, template_id, lines, amount_twd, status, basis_document_id, "
    "supporting_document_id, batch_id, adjustment_type, auto_reversal_date, reverses_journal_id"
)
# Set only on adjusting journals and their reversals (XAIOS-205): hashed when present, so the hash of every other
# journal stays what it was.
_ADJUSTING_COLUMNS = ("adjustment_type", "auto_reversal_date", "reverses_journal_id")
_HASHED_COLUMNS = tuple(
    c for c in _JOURNAL_COLUMNS.split(", ") if c not in ("status", "batch_id", *_ADJUSTING_COLUMNS)
)
# Documents of the parent's subledger dated in the period without their ledger posting (as close.initiate counts them).
# A credited invoice (XAIOS-243) has nothing left to post.
_UNPOSTED = {
    "receivables": "SELECT COUNT(*) FROM main.invoices i WHERE substr(i.issued_at, 1, 7) = ? AND i.status <> 'credited' "
    f"AND NOT EXISTS ({standing_posting('i.id')})",
    "payables": "SELECT COUNT(*) FROM main.supplier_invoices WHERE substr(invoice_date, 1, 7) = ? AND status <> 'posted'",
}


def journal_content_hash(journal: dict[str, Any]) -> str:
    """SHA-256 of what a journal books (not its status or batch); ``lines`` is the parsed array."""
    content = {column: journal[column] for column in _HASHED_COLUMNS}
    content.update({column: journal[column] for column in _ADJUSTING_COLUMNS if journal.get(column) is not None})
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def _journal(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["lines"] = json.loads(record["lines"])
    record["content_hash"] = journal_content_hash(record)
    return record


def _is_parent(connection: sqlite3.Connection, entity: str) -> bool:
    """Whether ``entity`` is the parent, which owns the rows of the tables without an entity column (XAIOS-203)."""
    row = connection.execute("SELECT role FROM main.entities WHERE id = ?", (entity,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"entity {common.shown(entity)} not found")
    return row["role"] == "parent"


@common.tool
def get_journal_templates(period: Any, entity_id: Any = None) -> dict[str, Any]:
    """Recurring journal templates due in ``period`` (every template is monthly), optionally of one entity."""
    _period(period)
    entity = common.check_optional_str("entity_id", entity_id)
    with closing(_connect()) as connection:
        rows = connection.execute(
            "SELECT id, basis_type, debit_account, credit_account, entities FROM main.journal_templates ORDER BY id"
        ).fetchall()
    templates = [{**dict(r), "entities": json.loads(r["entities"])} for r in rows]
    return {"templates": [t for t in templates if entity is None or entity in t["entities"]]}


@common.tool
def get_calculation_basis(basis_type: Any, period: Any, entity_id: Any) -> dict[str, Any]:
    """The registered calculation basis of one type, period and entity."""
    kind = common.check_str("basis_type", basis_type)
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT id, amount_twd, lines FROM main.calculation_bases WHERE basis_type = ? AND period = ? AND entity_id = ?",
            (kind, text, entity),
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"no calculation basis of type {common.shown(kind)} for this period and entity")
    return {"basis_document_id": row["id"], "amount_twd": row["amount_twd"], "lines": json.loads(row["lines"])}


@common.tool
def get_journal(journal_id: Any) -> dict[str, Any]:
    key = common.check_str("journal_id", journal_id)
    with closing(_connect()) as connection:
        row = connection.execute(f"SELECT {_JOURNAL_COLUMNS} FROM main.journals WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"journal {common.shown(key)} not found; use search_journals to list valid ids")
    return {"journal": _journal(row)}


@common.tool
def search_journals(
    period: Any, entity_id: Any = None, status: Any = None, template_id: Any = None, account_id: Any = None, limit: Any = None
) -> dict[str, Any]:
    text = _period(period)
    clauses, values = "", [text]
    for column, value in (("entity_id", entity_id), ("status", status), ("template_id", template_id)):
        checked = common.check_optional_str(column, value)
        if checked is not None:
            clauses += f" AND {column} = ?"
            values.append(checked)
    account = common.check_optional_str("account_id", account_id)
    if account is not None:
        clauses += " AND EXISTS (SELECT 1 FROM json_each(lines) WHERE json_extract(json_each.value, '$.account_id') = ?)"
        values.append(account)
    sql = f"SELECT {_JOURNAL_COLUMNS} FROM main.journals WHERE period = ?{clauses} ORDER BY id LIMIT ?"
    with closing(_connect()) as connection:
        rows = connection.execute(sql, (*values, common.check_limit(limit))).fetchall()
    return {"journals": [_journal(r) for r in rows]}


@common.tool
def get_posted_journals(period: Any, entity_ids: Any) -> dict[str, Any]:
    """Every posted journal of ``period`` of the entities, whichever case wrote it, without a limit (not a contract
    tool: read only by the gateway, XAIOS-253)."""
    text = _period(period)
    entities = common.check_str_list("entity_ids", entity_ids)
    marks = ", ".join("?" for _ in entities)
    with closing(_connect()) as connection:
        rows = connection.execute(
            f"SELECT {_JOURNAL_COLUMNS} FROM main.journals WHERE period = ? AND status = 'posted' "
            f"AND entity_id IN ({marks}) ORDER BY id", (text, *entities)
        ).fetchall()
    return {"journals": [_journal(r) for r in rows]}


def _subledger_total(connection: sqlite3.Connection, subledger: str, entity: str, parent: bool) -> Decimal:
    if subledger == "fixed_assets":
        rows = connection.execute("SELECT cost_twd, 1 FROM main.fixed_assets WHERE entity_id = ?", (entity,))
    elif not parent:
        return Decimal(0)
    elif subledger == "receivables":
        rows = connection.execute("SELECT open_twd, 1 FROM main.ar_items")
    elif subledger == "payables":
        rows = connection.execute("SELECT open_twd, 1 FROM main.ap_items")
    else:  # inventory: quantity of every status times the standard cost of the material
        rows = connection.execute(
            "SELECT s.in_inspection + s.unrestricted + s.blocked, m.std_cost_twd FROM main.stock_p2p s "
            "JOIN main.materials m ON m.id = s.id"
        )
    return sum((Decimal(str(a)) * Decimal(str(b)) for a, b in rows.fetchall()), Decimal(0))


@common.tool
def get_subledger_summary(subledger: Any, period: Any, entity_id: Any) -> dict[str, Any]:
    """Subledger total, its control account and balance up to ``period``, unposted documents and close status.

    The balance is signed by the account category, so a liability compares positively with its subledger.
    """
    name = common.check_str("subledger", subledger)
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    if name not in _SUBLEDGERS:
        raise ToolError("NOT_FOUND", f"subledger {common.shown(name)} not found; one of {', '.join(_SUBLEDGERS)}")
    with closing(_connect()) as connection:
        parent = _is_parent(connection, entity)
        accounts = connection.execute(
            "SELECT id, category FROM main.gl_accounts WHERE control_for = ? AND is_active = 1", (name,)
        ).fetchall()
        if len(accounts) != 1:
            raise ToolError("NOT_FOUND", f"subledger {name} has no single active control account")
        balance = _balance(connection, accounts[0]["id"], accounts[0]["category"], entity, text)
        total = _subledger_total(connection, name, entity, parent)
        unposted = 0
        if parent and name in _UNPOSTED:
            unposted = connection.execute(_UNPOSTED[name], (text,)).fetchone()[0]
        row = connection.execute(
            "SELECT status, close_run_id FROM main.subledger_status WHERE subledger = ? AND entity_id = ? AND period = ?",
            (name, entity, text),
        ).fetchone()
    return {
        "total_twd": _twd(total),
        "control_account_id": accounts[0]["id"],
        "control_account_balance_twd": _twd(balance),
        "unposted_documents": unposted,
        "status": row["status"] if row else "open",
        "close_run_id": row["close_run_id"] if row and row["status"] == "closed" else None,  # the run that closed it
    }


@common.tool
def get_account_balance(account_id: Any, period: Any, entity_id: Any) -> dict[str, Any]:
    """Ledger balance of one account and entity up to ``period``, and its open items dated up to the period end.

    The balance is signed by the account category, as in :func:`get_subledger_summary`.
    """
    key = common.check_str("account_id", account_id)
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    with closing(_connect()) as connection:
        if connection.execute("SELECT 1 FROM main.entities WHERE id = ?", (entity,)).fetchone() is None:
            raise ToolError("NOT_FOUND", f"entity {common.shown(entity)} not found")
        account = connection.execute("SELECT category FROM main.gl_accounts WHERE id = ?", (key,)).fetchone()
        if account is None:
            raise ToolError("NOT_FOUND", f"account {common.shown(key)} not found")
        balance = _balance(connection, key, account["category"], entity, text)
        items = connection.execute(
            "SELECT id, account_id, entity_id, amount_twd, date, source_document_id FROM main.open_items "
            "WHERE account_id = ? AND entity_id = ? AND date <= ? ORDER BY date, id",
            (key, entity, _period_end(text).isoformat()),
        ).fetchall()
    return {"balance": _twd(balance), "open_items": [dict(r) for r in items]}


# The reconciliation sources of the tenant list that are a subledger, and its name.
_SUBLEDGER_SOURCES = {
    "receivables_subledger": "receivables",
    "payables_subledger": "payables",
    "inventory_subledger": "inventory",
    "fixed_asset_register": "fixed_assets",
}


def _bank_balance(connection: sqlite3.Connection, period: str, entity: str) -> Decimal:
    """Opening balance dated the day before the period, plus the transactions of the period up to its end.

    Without such an opening balance (also when there is no statement at all) the balance cannot be computed and
    NOT_FOUND is raised: a missing statement is not evidence of 0.
    """
    first = date(int(period[:4]), int(period[5:]), 1)
    opening_date = (first - timedelta(days=1)).isoformat()
    lines = connection.execute(
        "SELECT direction, amount_twd, date, line_type FROM main.bank_statement_lines WHERE entity_id = ?", (entity,)
    ).fetchall()
    openings = [r for r in lines if r["line_type"] == "opening_balance" and r["date"] == opening_date]
    if not openings:
        raise ToolError("NOT_FOUND", f"there is no bank statement opening balance dated {opening_date}")
    end = _period_end(period).isoformat()
    moves = [r for r in lines if r["line_type"] == "transaction" and first.isoformat() <= r["date"][:10] <= end]
    return sum(
        (Decimal(str(r["amount_twd"])) * (1 if r["direction"] == "credit" else -1) for r in (*openings, *moves)),
        Decimal(0),
    )


@common.tool
def get_reconciliation_support(source: Any, period: Any, entity_id: Any) -> dict[str, Any]:
    """Balance of one supporting source of the reconciliation list, outside the general ledger (gateway only).

    A contract liability schedule without rows is 0 (D59); an unknown source, a source that cannot be read, a
    missing bank statement and a missing goods-received-not-invoiced report are errors.
    """
    name = common.check_str("source", source)
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    with closing(_connect()) as connection:
        parent = _is_parent(connection, entity)
        if name == "bank_statement":
            balance = _bank_balance(connection, text, entity)
        elif name in _SUBLEDGER_SOURCES:
            if not parent and name != "fixed_asset_register":  # these documents carry no entity: they are the parent's
                raise ToolError("NOT_FOUND", f"there is no {name} of {common.shown(entity)}")
            balance = _subledger_total(connection, _SUBLEDGER_SOURCES[name], entity, parent)
        elif name == "goods_received_not_invoiced_report":
            rows = connection.execute(
                "SELECT amount_twd FROM main.calculation_bases "
                "WHERE basis_type = 'goods_received_not_invoiced' AND period = ? AND entity_id = ?",
                (text, entity),
            ).fetchall()
            if not rows:  # a period without such goods has a report of 0; a missing report proves nothing
                raise ToolError("NOT_FOUND", f"there is no goods-received-not-invoiced report for {text} of {entity}")
            balance = sum((Decimal(str(r[0])) for r in rows), Decimal(0))
        elif name == "contract_liability_schedule":
            rows = connection.execute(
                "SELECT amount_twd FROM main.contract_liability_schedule WHERE entity_id = ? AND period <= ?",
                (entity, text),
            ).fetchall()
            balance = sum((Decimal(str(r[0])) for r in rows), Decimal(0))
        else:
            raise ToolError("NOT_FOUND", f"reconciliation source {common.shown(name)} not found")
    return {"balance_twd": _twd(balance)}


def _balance(connection: sqlite3.Connection, account: str, category: str, entity: str, period: str) -> Decimal:
    """Cumulative balance up to ``period``: debit minus credit for assets and expenses, credit minus debit otherwise."""
    debit, credit = connection.execute(
        "SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0) FROM main.gl_entries "
        "WHERE account_id = ? AND entity_id = ? AND period <= ?",
        (account, entity, period),
    ).fetchone()
    balance = Decimal(str(debit)) - Decimal(str(credit))
    return balance if category in ("asset", "expense") else -balance


@common.tool
def get_gl_account(account_id: Any) -> dict[str, Any]:
    """One ledger account (not a contract tool: read only by the gateway through the adapter)."""
    key = common.check_str("account_id", account_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT id, name, category, control_for, is_active FROM main.gl_accounts WHERE id = ?", (key,)
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"account {common.shown(key)} not found")
    return {"account": {**dict(row), "is_active": bool(row["is_active"])}}


# ---------------------------------------------------------------------------------------------------------------
# R2R financial statements (XAIOS-228). ONE calculation, ONE content hash and ONE ledger position, shared by the
# write (inside its transaction), the preview and the gateway.
# ---------------------------------------------------------------------------------------------------------------
# Statement line -> the account category it may hold, in presentation order.
_STATEMENT_LINES = {
    "cash": "asset",
    "receivables": "asset",
    "inventory": "asset",
    "other_current_assets": "asset",
    "fixed_assets_net": "asset",
    "payables": "liability",
    "taxes_and_accruals": "liability",
    "share_capital": "equity",
    "retained_earnings": "equity",
    "revenue": "revenue",
    "cost_of_sales": "expense",
    "operating_expenses": "expense",
}
_CASH_FLOW_CATEGORIES = ("cash", "operating", "investing", "financing")
STATEMENT_NAMES = ("balance_sheet", "income_statement", "equity_statement", "cash_flow_statement")
# The lines whose change against the comparison period may be material: the account lines, never the subtotals.
_COMPARED_LINES = tuple(
    f"income_statement.{line}" if category in ("revenue", "expense") else f"balance_sheet.{line}"
    for line, category in _STATEMENT_LINES.items()
) + ("balance_sheet.unclosed_net_income",)


def _previous_period(period: str) -> str:
    return (date(int(period[:4]), int(period[5:]), 1) - timedelta(days=1)).isoformat()[:7]


def _amount(value: Decimal) -> float:
    return _twd(value) + 0.0  # never -0.0: the content hash is taken of the JSON text


def account_mapping(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every row of the account mapping with the chart category of its account."""
    rows = connection.execute(
        "SELECT m.account_id, m.line, m.cash_flow_category, a.category FROM main.account_mapping m "
        "LEFT JOIN main.gl_accounts a ON a.id = m.account_id ORDER BY m.account_id"
    ).fetchall()
    return [dict(zip(("account_id", "line", "cash_flow_category", "category"), row, strict=True)) for row in rows]


def _statements_of(
    trial_balance: Callable[[str], list[dict[str, Any]]], mapping: dict[str, dict[str, Any]], period: str
) -> tuple[dict[str, dict[str, Decimal]], list[tuple[str, Decimal, Decimal]], set[str]]:
    """The four statements of one period, the two independently computed sides of each tie-out and the accounts
    with entries that are not mapped to a line of their own category."""
    unmapped: set[str] = set()
    cumulative = []  # account -> debit minus credit, through the previous period and through the period
    for upto in (_previous_period(period), period):
        balances = {}
        for line in trial_balance(upto):
            debit, credit = Decimal(str(line["debit"])), Decimal(str(line["credit"]))
            account = line["account_id"]
            entry = mapping.get(account)
            if entry is None:
                if debit or credit:
                    unmapped.add(account)
                continue
            balances[account] = debit - credit
        cumulative.append(balances)
    begin, end = cumulative
    movement = {a: end.get(a, Decimal(0)) - begin.get(a, Decimal(0)) for a in mapping}

    def total(values: dict[str, Decimal], line: str) -> Decimal:
        return sum((values.get(a, Decimal(0)) for a, m in mapping.items() if m["line"] == line), Decimal(0))

    def of(values: dict[str, Decimal], *categories: str) -> Decimal:
        return sum((values.get(a, Decimal(0)) for a, m in mapping.items() if m["category"] in categories), Decimal(0))

    sheet: dict[str, Decimal] = {}
    for section, sign, subtotal in (("asset", 1, "total_assets"), ("liability", -1, "total_liabilities"),
                                    ("equity", -1, "total_equity")):
        lines = [name for name, category in _STATEMENT_LINES.items() if category == section]
        sheet.update({name: sign * total(end, name) for name in lines})
        if section == "equity":  # no closing entries: what revenue and expense earned so far belongs to equity
            sheet["unclosed_net_income"] = -of(end, "revenue", "expense")
            lines.append("unclosed_net_income")
        sheet[subtotal] = sum((sheet[name] for name in lines), Decimal(0))
    sheet["total_liabilities_and_equity"] = sheet["total_liabilities"] + sheet["total_equity"]

    income = {
        "revenue": -total(movement, "revenue"),
        "cost_of_sales": total(movement, "cost_of_sales"),
        "operating_expenses": total(movement, "operating_expenses"),
    }
    income["gross_profit"] = income["revenue"] - income["cost_of_sales"]
    income["net_income"] = income["gross_profit"] - income["operating_expenses"]
    income = {name: income[name] for name in ("revenue", "cost_of_sales", "gross_profit", "operating_expenses", "net_income")}

    equity = {
        "beginning_equity": -of(begin, "equity") - of(begin, "revenue", "expense"),
        "net_income": income["net_income"],
        "direct_movements": -of(movement, "equity"),
    }
    equity["ending_equity"] = sum(equity.values(), Decimal(0))

    # Indirect method: net income, then the cash effect of every non-cash balance sheet account by its class.
    flows: dict[str, Decimal] = {"net_income": income["net_income"]}
    totals = {}
    for kind in ("operating", "investing", "financing"):
        for name, category in _STATEMENT_LINES.items():
            accounts = [a for a, m in mapping.items() if m["line"] == name and m["cash_flow_category"] == kind
                        and category in ("asset", "liability", "equity")]
            if accounts:
                flows[f"{kind}.{name}"] = -sum((movement[a] for a in accounts), Decimal(0))
        totals[kind] = sum((v for k, v in flows.items() if k.startswith(f"{kind}.")), Decimal(0))
    totals["operating"] += income["net_income"]
    cash = [a for a, m in mapping.items() if m["cash_flow_category"] == "cash"]
    flows.update({f"{kind}_total": value for kind, value in totals.items()})
    flows["net_change_in_cash"] = sum(totals.values(), Decimal(0))
    flows["cash_beginning"] = sum((begin.get(a, Decimal(0)) for a in cash), Decimal(0))
    flows["cash_ending"] = sum((end.get(a, Decimal(0)) for a in cash), Decimal(0))

    net_assets_change = of(movement, "asset", "liability")  # debit minus credit: assets less liabilities
    ties = [
        ("balance_sheet", sheet["total_assets"], sheet["total_liabilities_and_equity"]),
        ("net_income", income["net_income"], net_assets_change - equity["direct_movements"]),
        ("cash_flow", flows["net_change_in_cash"], flows["cash_ending"] - flows["cash_beginning"]),
    ]
    statements = dict(zip(STATEMENT_NAMES, (sheet, income, equity, flows), strict=True))
    return statements, ties, unmapped


def calculate_statements(
    trial_balance: Callable[[str], list[dict[str, Any]]],
    mapping: list[dict[str, Any]],
    *,
    entity_id: str,
    period: str,
    comparison_period: str | None = None,
    variance_explanations: list[dict[str, Any]] | None = None,
    thresholds: tuple[Decimal, Decimal] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The content of a statements version and the unmapped accounts.

    ``trial_balance(period)`` returns the cumulative trial balance lines through that period. ``thresholds`` is
    ``(percent, amount)`` of the tenant variance rule; without it a comparison has ``material_variances`` None.
    A line is material when it changed by more than the amount and by more than the percentage of the comparison
    value; a comparison value of 0 counts as over the percentage.
    """
    # A line that is unknown, of another category than the account, or an unknown cash flow class is no mapping.
    valid = {
        m["account_id"]: m for m in mapping
        if _STATEMENT_LINES.get(m["line"]) is not None and _STATEMENT_LINES[m["line"]] == m["category"]
        and m["cash_flow_category"] in _CASH_FLOW_CATEGORIES
    }
    current, ties, unmapped = _statements_of(trial_balance, valid, period)
    compared = None
    if comparison_period is not None:
        compared, _, more = _statements_of(trial_balance, valid, comparison_period)
        unmapped |= more
    statements: dict[str, list[dict[str, Any]]] = {}
    material: list[dict[str, Any]] | None = None if comparison_period is not None and thresholds is None else []
    for name, lines in current.items():
        statements[name] = []
        for line, value in lines.items():
            entry: dict[str, Any] = {"line": line, "value": _amount(value)}
            if compared is not None:
                base = compared[name].get(line, Decimal(0))
                change = value - base
                entry.update(comparison=_amount(base), change=_amount(change))
                key = f"{name}.{line}"
                if (material is not None and thresholds is not None and key in _COMPARED_LINES
                        and abs(change) > thresholds[1]
                        and (base == 0 or abs(change) * 100 > thresholds[0] * abs(base))):
                    material.append({**entry, "line": key})
            statements[name].append(entry)
    content = {
        "period": period,
        "entity_id": entity_id,
        "comparison_period": comparison_period,
        "statements": statements,
        "tie_outs": [{"id": name, "left": _amount(a), "right": _amount(b), "passed": a == b} for name, a, b in ties],
        "material_variances": material,
        "variance_explanations": [
            {key: item[key] for key in ("line", "text", "evidence")} for item in variance_explanations or []
        ],
    }
    return content, sorted(unmapped)


def statements_content_hash(content: dict[str, Any]) -> str:
    """SHA-256 of the line values, tie-outs, variances and explanations; no version id, ledger position or time."""
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def statement_references(content: dict[str, Any]) -> list[tuple[str, float]]:
    """``(key, value)`` of every figure; a version's reference id is ``<version id>:<key>``."""
    found: list[tuple[str, float]] = []
    for name, lines in content["statements"].items():
        for entry in lines:
            key = f"{name}.{entry['line']}"
            found.append((key, entry["value"]))
            found += [(f"{key}.{part}", entry[part]) for part in ("comparison", "change") if part in entry]
    for tie in content["tie_outs"]:
        found += [(f"tie_outs.{tie['id']}.{side}", tie[side]) for side in ("left", "right")]
    return found


def statement_lines() -> tuple[str, ...]:
    """The line keys a variance explanation may name."""
    return _COMPARED_LINES


def gl_position(connection: sqlite3.Connection, period: str, entities: list[str]) -> list[dict[str, Any]]:
    """The ledger position of D60: per entity the entries of ``period`` and of all earlier periods (locked or not),
    each as their number and highest sequence (rowid; 0 without entries). Callable inside a write transaction."""
    position = []
    for entity in sorted(entities):
        for scope, operator in (("period", "="), ("earlier", "<")):
            count, highest = connection.execute(
                f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM main.gl_entries WHERE entity_id = ? AND period {operator} ?",
                (entity, period),
            ).fetchone()
            position.append({"entity_id": entity, "scope": scope, "entry_count": count, "max_seq": highest})
    return position


# ---------------------------------------------------------------------------------------------------------------
# R2R disclosure package (XAIOS-222). ONE schedule calculation and ONE content hash, shared by the read tool, the
# write (inside its transaction) and the gateway; the sign-off (XAIOS-207) recomputes with the same functions.
# ---------------------------------------------------------------------------------------------------------------
SCHEDULE_NAMES = (
    "receivables_aging",
    "payables_aging",
    "fixed_asset_movement",
    "related_party_balances_and_transactions",
    "revenue_by_product",
)
REFERENCE_PATTERN = re.compile(r"\{\{ref:([^{}]*)\}\}")
_NO_PRODUCT_DIMENSION = "無產品維度"
_REVENUE_ACCOUNT = "4101"
# Days past due at the period end -> line; the last one takes everything older.
_AGING_LINES = (("not_due", 0), ("overdue_1_30", 30), ("overdue_31_60", 60), ("overdue_61_90", 90))
_AGING_OLDEST = "overdue_over_90"
# Open items with the due date and the date of the invoice they come from (both subledgers belong to the parent).
_AGING_SOURCES = {
    "receivables_aging": "SELECT a.open_twd, i.due_date, i.issued_at FROM main.ar_items a "
    "LEFT JOIN main.invoices i ON i.id = a.invoice_id WHERE a.open_twd <> 0",
    "payables_aging": "SELECT a.open_twd, a.due_date, s.invoice_date FROM main.ap_items a "
    "LEFT JOIN main.supplier_invoices s ON s.id = a.invoice_id WHERE a.open_twd <> 0",
}


def _category(connection: sqlite3.Connection, account: str) -> str:
    row = connection.execute("SELECT category FROM main.gl_accounts WHERE id = ?", (account,)).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", f"account {common.shown(account)} of a disclosure schedule does not exist")
    return str(row[0])


def _aging_lines(connection: sqlite3.Connection, name: str, period: str, entity: str) -> dict[str, Decimal]:
    end = _period_end(period)
    lines = {line: Decimal(0) for line in (*(line for line, _ in _AGING_LINES), _AGING_OLDEST)}
    # not _is_parent: a write transaction reads plain tuples, not named rows
    role = connection.execute("SELECT role FROM main.entities WHERE id = ?", (entity,)).fetchone()
    if role is None:
        raise ToolError("NOT_FOUND", f"entity {common.shown(entity)} not found")
    if role[0] == "parent":
        for amount, due, dated in connection.execute(_AGING_SOURCES[name]).fetchall():
            try:
                if date.fromisoformat(dated[:10]) > end:
                    continue  # invoiced after the period: not in the ledger balance of the period end either
                days = (end - date.fromisoformat(due[:10])).days
            except (TypeError, ValueError) as exc:  # never guess a bucket
                raise ToolError("NOT_FOUND", f"an open item of {name} has no readable invoice or due date") from exc
            bucket = next((line for line, limit in _AGING_LINES if days <= limit), _AGING_OLDEST)
            lines[bucket] += Decimal(str(amount))
    lines["total"] = sum(lines.values(), Decimal(0))
    return lines


def _fixed_asset_lines(connection: sqlite3.Connection, period: str, entity: str) -> dict[str, Decimal]:
    before = _previous_period(period)
    lines: dict[str, Decimal] = {}
    # 1609 is a contra asset: shown with its credit balance as a positive number.
    for label, account, sign in (("cost", "1600", 1), ("accumulated_depreciation", "1609", -1)):
        category = _category(connection, account)
        begin = sign * _balance(connection, account, category, entity, before)
        end = sign * _balance(connection, account, category, entity, period)
        lines.update({f"{label}_beginning": begin, f"{label}_movement": end - begin, f"{label}_ending": end})
    lines["net_ending"] = lines["cost_ending"] - lines["accumulated_depreciation_ending"]
    return lines


def _related_party_lines(connection: sqlite3.Connection, period: str, entity: str) -> dict[str, Decimal]:
    pairs = connection.execute(
        "SELECT receivable_account, payable_account FROM main.intercompany_pairs WHERE entity_a = ? OR entity_b = ?",
        (entity, entity),
    ).fetchall()
    if not pairs:
        raise ToolError("NOT_FOUND", "the intercompany accounts of the entity cannot be read")
    lines: dict[str, Decimal] = {}
    for label, column in (("receivable", 0), ("payable", 1)):
        ending = debits = credits_ = Decimal(0)
        for account in sorted({pair[column] for pair in pairs}):
            ending += _balance(connection, account, _category(connection, account), entity, period)
            for debit, credit in connection.execute(
                "SELECT debit, credit FROM main.gl_entries WHERE account_id = ? AND entity_id = ? AND period = ?",
                (account, entity, period),
            ):
                debits += Decimal(str(debit))
                credits_ += Decimal(str(credit))
        lines.update({f"{label}_ending": ending, f"{label}_period_debit": debits, f"{label}_period_credit": credits_})
    return lines


def disclosure_schedule(
    connection: sqlite3.Connection, name: str, period: str, entity: str, version_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One schedule from the ledger and subledgers now, and its ``{ref, key, value}`` references.

    A reference id is ``<statements version id>:schedules.<schedule>.<line>``. A schedule without rows totals 0;
    data that cannot be read raises ``ToolError``. Callable inside a write transaction.
    """
    notes: list[str] = []
    open_items: list[str] = []
    entries: list[str] | None = None
    if name in _AGING_SOURCES:
        lines = _aging_lines(connection, name, period, entity)
    elif name == "fixed_asset_movement":
        lines = _fixed_asset_lines(connection, period, entity)
    elif name == "related_party_balances_and_transactions":
        lines = _related_party_lines(connection, period, entity)
    elif name == "revenue_by_product":
        _category(connection, _REVENUE_ACCOUNT)
        rows = connection.execute(
            "SELECT entry_no, debit, credit FROM main.gl_entries WHERE account_id = ? AND entity_id = ? AND period = ?",
            (_REVENUE_ACCOUNT, entity, period),
        ).fetchall()
        lines = {"total": sum((Decimal(str(c)) - Decimal(str(d)) for _, d, c in rows), Decimal(0))}
        entries = sorted({row[0] for row in rows})
        notes, open_items = [_NO_PRODUCT_DIMENSION], [_NO_PRODUCT_DIMENSION]
    else:
        raise ToolError("NOT_FOUND", f"disclosure schedule {common.shown(name)} not found; one of {', '.join(SCHEDULE_NAMES)}")
    schedule: dict[str, Any] = {
        "schedule": name,
        "statements_version_id": version_id,
        "period": period,
        "entity_id": entity,
        "lines": [{"line": line, "value": _amount(value)} for line, value in lines.items()],
        "notes": notes,
        "open_items": open_items,
    }
    if entries is not None:
        schedule["entries"] = entries  # the ledger entries the row is made of
    references = [
        {"ref": f"{version_id}:{key}", "key": key, "value": item["value"]}
        for item in schedule["lines"]
        for key in (f"schedules.{name}.{item['line']}",)
    ]
    return schedule, references


def disclosure_content(
    *,
    version_id: str,
    statements_hash: str,
    period: str,
    entity_id: str,
    statement_refs: list[dict[str, Any]],
    schedules: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    narrative_sections: list[dict[str, str]],
) -> dict[str, Any]:
    """The content of a disclosure package; ``references`` holds the figures the narrative cites, with their values."""
    known = {r["ref"]: r["value"] for r in [*statement_refs, *(r for _, refs in schedules for r in refs)]}
    cited = {
        ref
        for section in narrative_sections
        for field in (section["title"], section["text"])
        for ref in REFERENCE_PATTERN.findall(field)
        if ref in known
    }
    ordered = sorted((schedule for schedule, _ in schedules), key=lambda s: SCHEDULE_NAMES.index(s["schedule"]))
    return {
        "statements_version_id": version_id,
        "statements_content_hash": statements_hash,
        "period": period,
        "entity_id": entity_id,
        "schedules": ordered,
        "narrative_sections": [{"title": s["title"], "text": s["text"]} for s in narrative_sections],
        "references": [{"ref": ref, "value": known[ref]} for ref in sorted(cited)],
        "open_items": [f"{s['schedule']}: {item}" for s in ordered for item in s["open_items"]],
    }


def calculate_disclosure(
    connection: sqlite3.Connection, version_id: str, schedule_ids: list[str], narrative_sections: list[dict[str, str]]
) -> dict[str, Any]:
    """The disclosure content as the ledger gives it now, on the caller's connection (also inside a write)."""
    row = connection.execute(
        "SELECT period, entity_id, content_hash, refs FROM main.statements_versions WHERE id = ?", (version_id,)
    ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", "no such statements version")
    period, entity, statements_hash, refs = row
    return disclosure_content(
        version_id=version_id, statements_hash=statements_hash, period=period, entity_id=entity,
        statement_refs=json.loads(refs),
        schedules=[disclosure_schedule(connection, name, period, entity, version_id) for name in schedule_ids],
        narrative_sections=narrative_sections,
    )


def disclosure_content_hash(content: dict[str, Any]) -> str:
    """SHA-256 of the statements version, schedules, narrative and cited figures; no package id or time."""
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def signed_content_hash(
    connection: sqlite3.Connection, statements_version_id: str, disclosure_package_id: str
) -> str:
    """The content hash a sign-off records (XAIOS-207), computed again from the stored content of the statements
    version and its disclosure package; also for the audit package and publication. Callable inside a write.

    Raises ``ToolError`` (``NOT_FOUND``) when either cannot be read, the package is not of the version, or stored
    content no longer matches its stored hash.
    """
    version = connection.execute(
        "SELECT period, entity_id, comparison_period, statements, tie_outs, material_variances, "
        "variance_explanations, content_hash FROM main.statements_versions WHERE id = ?", (statements_version_id,)
    ).fetchone()
    package = connection.execute(
        "SELECT statements_version_id, period, entity_id, schedules, narrative_sections, refs, open_items, "
        "content_hash FROM main.disclosure_packages WHERE id = ?", (disclosure_package_id,)
    ).fetchone()
    if version is None or package is None or package[0] != statements_version_id:
        raise ToolError("NOT_FOUND", "no such statements version and disclosure package of it")
    try:
        statements_hash = statements_content_hash({
            "period": version[0],
            "entity_id": version[1],
            "comparison_period": version[2],
            **{key: json.loads(text) for key, text in zip(
                ("statements", "tie_outs", "material_variances", "variance_explanations"), version[3:7], strict=True)},
        })
        package_hash = disclosure_content_hash({
            "statements_version_id": package[0],
            "statements_content_hash": statements_hash,
            "period": package[1],
            "entity_id": package[2],
            **{key: json.loads(text) for key, text in zip(
                ("schedules", "narrative_sections", "references", "open_items"), package[3:7], strict=True)},
        })
    except (TypeError, ValueError) as exc:
        raise ToolError("NOT_FOUND", "the stored content cannot be read") from exc
    if statements_hash != version[7] or package_hash != package[7]:
        raise ToolError("NOT_FOUND", "the stored content does not match its recorded hash")
    signed = {"statements_content_hash": statements_hash, "disclosure_content_hash": package_hash}
    return hashlib.sha256(canonical_json(signed).encode("utf-8")).hexdigest()


@common.tool
def get_signed_content_hash(statements_version_id: Any, disclosure_package_id: Any) -> dict[str, Any]:
    """:func:`signed_content_hash` (not a contract tool: read only by the gateway)."""
    version_id = common.check_str("statements_version_id", statements_version_id)
    package_id = common.check_str("disclosure_package_id", disclosure_package_id)
    with closing(_connect()) as connection:
        return {"content_hash": signed_content_hash(connection, version_id, package_id)}


@common.tool
def get_latest_disclosure_package(statements_version_id: Any) -> dict[str, Any]:
    """The id of the latest active disclosure package of a statements version (not a contract tool)."""
    version_id = common.check_str("statements_version_id", statements_version_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT id FROM main.disclosure_packages WHERE statements_version_id = ? AND status = 'active' "
            "ORDER BY rowid DESC LIMIT 1", (version_id,)
        ).fetchone()
    if row is None:
        raise ToolError("NOT_FOUND", "no active disclosure package of this statements version")
    return {"package_id": row[0]}


@common.tool
def get_disclosure_schedule(schedule: Any, statements_version_id: Any) -> dict[str, Any]:
    """One disclosure schedule of the period and entity of a statements version, computed from the books now."""
    name = common.check_str("schedule", schedule)
    version_id = common.check_str("statements_version_id", statements_version_id)
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT period, entity_id FROM main.statements_versions WHERE id = ?", (version_id,)
        ).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", "no such statements version")
        schedule, references = disclosure_schedule(connection, name, row["period"], row["entity_id"], version_id)
    return {"schedule": schedule, "references": references}


@common.tool
def get_gl_position(period: Any, entity_id: Any) -> dict[str, Any]:
    """The ledger position of :func:`gl_position` now (not a contract tool: read only by the gateway)."""
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    with closing(_connect()) as connection:
        return {"position": gl_position(connection, text, [entity])}


@common.tool
def get_posting_status(period: Any = None, without_clock: Any = None) -> dict[str, Any]:
    """Whether the parent's ``period`` takes an O2C or P2P posting (not a contract tool: read only by the gateway).

    Without ``period``: the month of the ERP clock, as the writes that date themselves take it; without a clock row,
    the month of ``without_clock`` or of the system time.
    """
    text = None if period is None else _period(period)
    other = common.check_optional_str("without_clock", without_clock)
    with closing(_connect()) as connection:
        if text is None:
            row = connection.execute("SELECT sim_time FROM main.clock WHERE id = 1").fetchone()
            now = row[0] if row is not None else other or connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            ).fetchone()[0]
            text = str(now)[:7]
        reason = ledger_posting_refusal(connection, text)
    return {"posting": {"period": text, "entity_id": LEDGER_ENTITY, "open": reason is None, "reason": reason}}


@common.tool
def get_account_mapping() -> dict[str, Any]:
    """The account mapping (contract: undeclared, read only by the gateway)."""
    with closing(_connect()) as connection:
        return {"mapping": account_mapping(connection)}


@common.tool
def get_statement_calculation(period: Any, entity_id: Any, comparison_period: Any = None) -> dict[str, Any]:
    """The statements as the ERP computes them from the ledger now; nothing is stored (contract: undeclared)."""
    text = _period(period)
    entity = common.check_str("entity_id", entity_id)
    other = None if comparison_period is None else _period(comparison_period)
    with closing(_connect()) as connection:
        content, unmapped = calculate_statements(
            lambda upto: _trial_lines(connection, entity, upto), account_mapping(connection),
            entity_id=entity, period=text, comparison_period=other,
        )
    return {"statements": content["statements"], "unmapped_accounts": unmapped}


@common.tool
def get_financial_statements(version_id: Any = None, period: Any = None) -> dict[str, Any]:
    """One statements version by id, or the latest active version of ``period``."""
    key = common.check_optional_str("version_id", version_id)
    text = None if period is None else _period(period)
    if key is None and text is None:
        raise ToolError("SCHEMA_VIOLATION", "give version_id or period")
    clauses, values = [], []
    if key is not None:
        clauses.append("id = ?")
        values.append(key)
    else:
        clauses.append("status = 'active'")
    if text is not None:
        clauses.append("period = ?")
        values.append(text)
    with closing(_connect()) as connection:
        row = connection.execute(
            f"SELECT * FROM main.statements_versions WHERE {' AND '.join(clauses)} ORDER BY rowid DESC LIMIT 1", values
        ).fetchone()
        if row is None:
            raise ToolError("NOT_FOUND", "no such statements version")
        position = [
            dict(r) for r in connection.execute(
                "SELECT entity_id, scope, entry_count, max_seq FROM main.statements_gl_positions "
                "WHERE version_id = ? ORDER BY entity_id, scope DESC", (row["id"],)
            )
        ]
    header = ("case_id", "close_run_id", "period", "entity_id", "comparison_period", "content_hash", "status",
              "generated_at")
    statements = {
        "version_id": row["id"],
        **{column: row[column] for column in header},
        **json.loads(row["statements"]),
        "gl_position": position,
        "material_variances": json.loads(row["material_variances"]),
        "variance_explanations": [
            {**item, "text": common.untrusted(item["text"])} for item in json.loads(row["variance_explanations"])
        ],
    }
    return {"statements": statements, "tie_outs": json.loads(row["tie_outs"]), "references": json.loads(row["refs"])}
