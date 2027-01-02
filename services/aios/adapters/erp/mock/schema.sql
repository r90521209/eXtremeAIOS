-- Mock ERP tables of O2C slice A (docs/specs/mock-erp.md section 1).
-- There is no migration mechanism: `python -m aios.tools.demo reset` rebuilds the database.
-- STRICT keeps text out of numeric columns, so the CHECK constraints cannot be bypassed.
-- Foreign keys are enforced per connection (see db.connect_readwrite).

CREATE TABLE customers (
    id                 TEXT PRIMARY KEY NOT NULL,
    name               TEXT NOT NULL,
    tax_id             TEXT,
    contact_name       TEXT,
    contact_email      TEXT,
    registered_address TEXT,
    payment_terms      TEXT,
    credit_limit_twd   REAL NOT NULL,
    ar_open_twd        REAL NOT NULL,
    ar_overdue_twd     REAL NOT NULL,
    status             TEXT NOT NULL
) STRICT;

CREATE TABLE products (
    id             TEXT PRIMARY KEY NOT NULL,
    name           TEXT NOT NULL,
    uom            TEXT NOT NULL,
    std_cost_twd   REAL NOT NULL,
    lead_time_days INTEGER NOT NULL
) STRICT;

CREATE TABLE price_breaks (
    product_id TEXT NOT NULL REFERENCES products (id),
    min_qty    REAL NOT NULL,
    unit_price REAL NOT NULL,
    currency   TEXT NOT NULL,
    PRIMARY KEY (product_id, min_qty)
) STRICT;

CREATE TABLE inventory (
    product_id TEXT PRIMARY KEY NOT NULL REFERENCES products (id),
    on_hand    REAL NOT NULL CHECK (on_hand >= 0),
    reserved   REAL NOT NULL CHECK (reserved >= 0)
) STRICT;

CREATE TABLE reservations (
    id         TEXT PRIMARY KEY NOT NULL,
    case_id    TEXT,
    order_id   TEXT NOT NULL REFERENCES sales_orders (id),
    product_id TEXT NOT NULL REFERENCES products (id),
    qty        REAL NOT NULL CHECK (qty > 0)
) STRICT;

CREATE TABLE shipments (
    id          TEXT PRIMARY KEY NOT NULL,
    order_id    TEXT NOT NULL REFERENCES sales_orders (id),
    case_id     TEXT,
    lines       TEXT NOT NULL,  -- JSON
    ship_to     TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('released', 'delivered')),
    released_at TEXT NOT NULL,
    delivered_at TEXT           -- set by delivery confirmation (XAIOS-152)
) STRICT;

-- invoice.issue (XAIOS-146): one invoice per shipment; its AR item is written in the same transaction.
-- Its compensation (XAIOS-243) marks the row credited and sets the AR item's open amount to 0; both rows stay.
CREATE TABLE invoices (
    id           TEXT PRIMARY KEY NOT NULL,
    invoice_no   TEXT NOT NULL,
    order_id     TEXT NOT NULL REFERENCES sales_orders (id),
    shipment_id  TEXT NOT NULL UNIQUE REFERENCES shipments (id),
    case_id      TEXT,
    subtotal_twd REAL NOT NULL CHECK (subtotal_twd > 0),
    tax_twd      REAL NOT NULL CHECK (tax_twd >= 0),
    total_twd    REAL NOT NULL CHECK (total_twd > 0),
    due_date     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('issued', 'credited')),
    issued_at    TEXT NOT NULL
) STRICT;

CREATE TABLE ar_items (
    id           TEXT PRIMARY KEY NOT NULL,
    invoice_id   TEXT NOT NULL UNIQUE REFERENCES invoices (id),
    original_twd REAL NOT NULL CHECK (original_twd > 0),
    open_twd     REAL NOT NULL CHECK (open_twd >= 0)
) STRICT;

CREATE TABLE quotations (
    id            TEXT PRIMARY KEY NOT NULL,
    case_id       TEXT,
    customer_id   TEXT NOT NULL REFERENCES customers (id),
    lines         TEXT,  -- JSON
    payment_terms TEXT,
    valid_until   TEXT,
    status        TEXT   -- issued, accepted, rejected, cancelled
) STRICT;

CREATE TABLE sales_orders (
    id                 TEXT PRIMARY KEY NOT NULL,
    case_id            TEXT,
    customer_id        TEXT NOT NULL REFERENCES customers (id),
    source_document_id TEXT,
    lines              TEXT,  -- JSON
    payment_terms      TEXT,
    credit_status      TEXT,  -- credit_hold, released
    status             TEXT,
    requested_date     TEXT   -- nullable
) STRICT;

-- contract.finalize (XAIOS-248): the terms are those of the quotation, so none are stored here.
CREATE TABLE contracts (
    id        TEXT PRIMARY KEY NOT NULL,
    case_id   TEXT,
    quote_id  TEXT NOT NULL REFERENCES quotations (id),
    status    TEXT NOT NULL CHECK (status IN ('sent_for_signature', 'signed', 'cancelled')),
    signed_at TEXT
) STRICT;

-- One live contract per quotation.
CREATE UNIQUE INDEX one_contract_per_quote ON contracts (quote_id) WHERE status <> 'cancelled';

-- production_order.create (XAIOS-248): one released order per sales order and product (checked inside the write).
CREATE TABLE production_orders (
    id       TEXT PRIMARY KEY NOT NULL,
    case_id  TEXT,
    order_id TEXT NOT NULL REFERENCES sales_orders (id),
    lines    TEXT NOT NULL,  -- JSON
    due_date TEXT NOT NULL,
    status   TEXT NOT NULL CHECK (status IN ('released', 'completed', 'cancelled'))
) STRICT;

-- One row per journal line; the lines of one entry_no must balance (write_framework self-check).
-- entity_id (R2R, XAIOS-203): the legal entity whose ledger the line belongs to. The O2C and P2P writes do not
-- name an entity, so their lines belong to the default entity E-TW01 (the parent, which runs the operations).
CREATE TABLE gl_entries (
    entry_no     TEXT NOT NULL,
    case_id      TEXT,
    period       TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    debit        REAL NOT NULL CHECK (debit >= 0),
    credit       REAL NOT NULL CHECK (credit >= 0),
    reference_id TEXT,
    entity_id    TEXT NOT NULL DEFAULT 'E-TW01' REFERENCES entities (id)
) STRICT;

-- A message goes to exactly one recipient: a customer (O2C) or a supplier (P2P, XAIOS-181).
-- attachment is the system-generated document sent along (JSON), only used for suppliers so far.
CREATE TABLE outbox (
    id                  TEXT PRIMARY KEY NOT NULL,
    case_id             TEXT,
    customer_id         TEXT REFERENCES customers (id),
    recipient           TEXT,
    template            TEXT,
    content             TEXT,
    related_document_id TEXT,
    status              TEXT,
    supplier_id         TEXT REFERENCES suppliers (id),
    attachment          TEXT,
    CHECK ((customer_id IS NULL) <> (supplier_id IS NULL))
) STRICT;

-- Customer payments (XAIOS-147). payer holds the customer id and reference the invoice number; both are
-- compared by exact string. unapplied_twd is reduced by payment.apply; no GL entry is written here.
CREATE TABLE bank_receipts (
    id           TEXT PRIMARY KEY NOT NULL,
    case_id      TEXT,
    payer        TEXT NOT NULL,
    amount_twd   REAL NOT NULL CHECK (amount_twd > 0),
    reference    TEXT NOT NULL,
    unapplied_twd REAL NOT NULL CHECK (unapplied_twd >= 0),
    received_at  TEXT NOT NULL
) STRICT;

CREATE TABLE payment_applications (
    id          TEXT PRIMARY KEY NOT NULL,
    case_id     TEXT,
    receipt_id  TEXT NOT NULL REFERENCES bank_receipts (id),
    invoice_id  TEXT NOT NULL REFERENCES invoices (id),
    amount_twd  REAL NOT NULL CHECK (amount_twd > 0),
    applied_at  TEXT NOT NULL
) STRICT;

-- reconciliation.close (XAIOS-154): one closed reconciliation per order; the difference is the gateway's derived fact.
-- Its compensation (XAIOS-232) marks the row reopened; the row stays.
CREATE TABLE reconciliations (
    id             TEXT PRIMARY KEY NOT NULL,
    order_id       TEXT NOT NULL REFERENCES sales_orders (id),
    case_id        TEXT,
    status         TEXT NOT NULL CHECK (status IN ('closed', 'reopened')),
    difference_twd REAL NOT NULL,
    closed_at      TEXT NOT NULL
) STRICT;
CREATE UNIQUE INDEX one_closed_reconciliation_per_order ON reconciliations (order_id) WHERE status = 'closed';

-- report.publish (XAIOS-160): one published revenue report per period; the total is the gateway's derived fact.
-- Its compensation (XAIOS-232) marks the row withdrawn; the row stays.
CREATE TABLE revenue_reports (
    id        TEXT PRIMARY KEY NOT NULL,
    period    TEXT NOT NULL,
    case_id   TEXT,
    total_twd REAL NOT NULL,
    status    TEXT NOT NULL CHECK (status IN ('published', 'withdrawn')),
    published_at TEXT NOT NULL
) STRICT;
CREATE UNIQUE INDEX one_published_report_per_period ON revenue_reports (period) WHERE status = 'published';

CREATE TABLE events (
    seq                 INTEGER PRIMARY KEY,
    type                TEXT NOT NULL,
    case_id             TEXT,
    related_document_id TEXT,
    content             TEXT,
    occurred_at         TEXT,
    processed           INTEGER NOT NULL DEFAULT 0,
    source              TEXT   -- JSON, docs/specs/mock-erp.md section 4
) STRICT;

CREATE TABLE idempotency (
    key       TEXT PRIMARY KEY NOT NULL,
    operation TEXT NOT NULL,
    result    TEXT
) STRICT;

CREATE TABLE clock (
    id       INTEGER PRIMARY KEY CHECK (id = 1),  -- at most one row
    sim_time TEXT NOT NULL
) STRICT;

-- Events that become real when the simulated clock reaches due_at (docs/specs/mock-erp.md section 5).
-- seq is the scheduling order; fired = 1 once advance has written the row to events (never twice).
CREATE TABLE scheduled_events (
    seq                 INTEGER PRIMARY KEY,  -- rows are never deleted, so it only grows
    type                TEXT NOT NULL,
    case_id             TEXT,
    related_document_id TEXT,
    content             TEXT,
    due_at              TEXT NOT NULL,
    source              TEXT,  -- JSON, copied to events.source
    fired               INTEGER NOT NULL DEFAULT 0 CHECK (fired IN (0, 1))
) STRICT;

-- ---------------------------------------------------------------------------------------------
-- P2P tables (XAIOS-180, docs/specs/mock-erp.md section 1, "P2P tables"). Additions only.
-- `suppliers` has no write function anywhere (the vendor master is maintained outside this system).
-- ---------------------------------------------------------------------------------------------
CREATE TABLE company_sites (
    id      TEXT PRIMARY KEY NOT NULL,
    name    TEXT NOT NULL,
    address TEXT NOT NULL
) STRICT;

CREATE TABLE requesters (
    id                  TEXT PRIMARY KEY NOT NULL,
    name                TEXT NOT NULL,
    cost_centers        TEXT NOT NULL,  -- JSON array of cost center ids
    authority_limit_twd REAL NOT NULL CHECK (authority_limit_twd >= 0),
    status              TEXT NOT NULL
) STRICT;

-- remaining budget = budget_twd - committed_twd - spent_twd (computed, never stored)
CREATE TABLE cost_centers (
    id            TEXT PRIMARY KEY NOT NULL,
    name          TEXT NOT NULL,
    period        TEXT NOT NULL,
    budget_twd    REAL NOT NULL CHECK (budget_twd >= 0),
    committed_twd REAL NOT NULL CHECK (committed_twd >= 0),
    spent_twd     REAL NOT NULL CHECK (spent_twd >= 0)
) STRICT;

CREATE TABLE materials (
    id                      TEXT PRIMARY KEY NOT NULL,
    name                    TEXT NOT NULL,
    uom                     TEXT NOT NULL,
    std_cost_twd            REAL NOT NULL,
    last_purchase_price_twd REAL
) STRICT;

CREATE TABLE suppliers (
    id                      TEXT PRIMARY KEY NOT NULL,
    name                    TEXT NOT NULL,
    tax_id                  TEXT,
    contact_name            TEXT,
    contact_email           TEXT,
    payment_terms           TEXT,
    bank_code               TEXT,
    bank_account            TEXT,
    bank_account_changed_at TEXT,
    approved_for            TEXT NOT NULL,  -- JSON array of material ids
    status                  TEXT NOT NULL,
    purchasing_block        INTEGER NOT NULL CHECK (purchasing_block IN (0, 1)),
    payment_block           INTEGER NOT NULL CHECK (payment_block IN (0, 1))
) STRICT;

-- purchase_requisition.create (XAIOS-180): the estimate is the gateway's derived fact.
CREATE TABLE purchase_requisitions (
    id                   TEXT PRIMARY KEY NOT NULL,
    case_id              TEXT,
    requester_id         TEXT NOT NULL REFERENCES requesters (id),
    cost_center          TEXT NOT NULL REFERENCES cost_centers (id),
    lines                TEXT NOT NULL,  -- JSON
    needed_by            TEXT,
    justification        TEXT,
    estimated_amount_twd REAL NOT NULL CHECK (estimated_amount_twd > 0),
    status               TEXT NOT NULL CHECK (status IN ('open', 'cancelled'))
) STRICT;

-- budget.commit (XAIOS-180): one commitment per requisition; it raises cost_centers.committed_twd.
CREATE TABLE budget_commitments (
    id             TEXT PRIMARY KEY NOT NULL,
    case_id        TEXT,
    cost_center    TEXT NOT NULL REFERENCES cost_centers (id),
    requisition_id TEXT NOT NULL UNIQUE REFERENCES purchase_requisitions (id),
    amount_twd     REAL NOT NULL CHECK (amount_twd > 0),
    status         TEXT NOT NULL CHECK (status IN ('committed', 'released'))
) STRICT;

-- sourcing.shortlist (XAIOS-181): one sourcing event per requisition.
CREATE TABLE sourcing_events (
    id                          TEXT PRIMARY KEY NOT NULL,
    case_id                     TEXT,
    requisition_id              TEXT NOT NULL UNIQUE REFERENCES purchase_requisitions (id),
    supplier_ids                TEXT NOT NULL,  -- JSON array of supplier ids
    single_source_justification TEXT
) STRICT;

-- rfq.issue / rfq.award (XAIOS-181): the lines are copied from the requisition; recipients are the event's suppliers.
CREATE TABLE rfqs (
    id                TEXT PRIMARY KEY NOT NULL,
    case_id           TEXT,
    sourcing_event_id TEXT NOT NULL UNIQUE REFERENCES sourcing_events (id),
    lines             TEXT NOT NULL,  -- JSON
    quote_deadline    TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('sent', 'awarded', 'cancelled')),
    awarded_quote_id  TEXT
) STRICT;

-- A supplier's reply, written only by record_customer_input (input type supplier_quote); one per supplier.
CREATE TABLE supplier_quotes (
    id            TEXT PRIMARY KEY NOT NULL,
    case_id       TEXT,
    rfq_id        TEXT NOT NULL REFERENCES rfqs (id),
    supplier_id   TEXT NOT NULL REFERENCES suppliers (id),
    lines         TEXT NOT NULL,  -- JSON: material_id, qty, unit_price
    delivery_date TEXT NOT NULL,
    payment_terms TEXT,
    valid_until   TEXT NOT NULL,
    received_at   TEXT NOT NULL,
    note          TEXT,           -- untrusted text of the supplier
    UNIQUE (rfq_id, supplier_id)
) STRICT;

-- purchase_order.issue (XAIOS-182): the lines, prices and payment terms are copied from the awarded quote.
-- status becomes 'confirmed' only through record_customer_input (input type po_confirmation).
CREATE TABLE purchase_orders (
    id               TEXT PRIMARY KEY NOT NULL,
    case_id          TEXT,
    requisition_id   TEXT NOT NULL REFERENCES purchase_requisitions (id),
    rfq_id           TEXT NOT NULL REFERENCES rfqs (id),
    quote_id         TEXT NOT NULL REFERENCES supplier_quotes (id),
    supplier_id      TEXT NOT NULL REFERENCES suppliers (id),
    lines            TEXT NOT NULL,  -- JSON: material_id, qty, unit_price
    amount_twd       REAL NOT NULL CHECK (amount_twd > 0),
    payment_terms    TEXT,
    delivery_address TEXT NOT NULL,  -- the address of a registered company site
    promised_date    TEXT NOT NULL,  -- the delivery date of the quote
    status           TEXT NOT NULL CHECK (status IN ('issued', 'confirmed', 'cancelled')),
    open_qty         REAL NOT NULL
) STRICT;

-- purchase_contract.finalize (XAIOS-249): the terms are those of the order, so none are stored here.
-- status becomes 'signed' only through record_customer_input (input type contract_signature).
CREATE TABLE purchase_contracts (
    id        TEXT PRIMARY KEY NOT NULL,
    case_id   TEXT,
    po_id     TEXT NOT NULL REFERENCES purchase_orders (id),
    status    TEXT NOT NULL CHECK (status IN ('sent_for_signature', 'signed', 'cancelled')),
    signed_at TEXT
) STRICT;

-- One live contract per purchase order.
CREATE UNIQUE INDEX one_contract_per_po ON purchase_contracts (po_id) WHERE status <> 'cancelled';

-- Goods receipt and inspection (XAIOS-183). A delivery note exists only through record_customer_input
-- (input type goods_delivery), an inspection report only through input type inspection_result.
CREATE TABLE delivery_notes (
    id           TEXT PRIMARY KEY NOT NULL,
    case_id      TEXT,
    po_id        TEXT NOT NULL REFERENCES purchase_orders (id),
    supplier_id  TEXT NOT NULL REFERENCES suppliers (id),
    lines        TEXT NOT NULL,  -- JSON: material_id, qty
    delivered_at TEXT NOT NULL
) STRICT;

-- post_goods_receipt: the quantities are copied from the delivery note inside the write.
CREATE TABLE goods_receipts (
    id               TEXT PRIMARY KEY NOT NULL,
    case_id          TEXT,
    po_id            TEXT NOT NULL REFERENCES purchase_orders (id),
    delivery_note_id TEXT NOT NULL UNIQUE REFERENCES delivery_notes (id),
    lines            TEXT NOT NULL,  -- JSON: material_id, qty
    status           TEXT NOT NULL CHECK (status IN ('posted', 'accepted', 'rejected')),
    received_at      TEXT NOT NULL
) STRICT;

-- id is the material id; a row exists once the material has been received.
CREATE TABLE stock_p2p (
    id            TEXT PRIMARY KEY NOT NULL REFERENCES materials (id),
    in_inspection REAL NOT NULL CHECK (in_inspection >= 0),
    unrestricted  REAL NOT NULL CHECK (unrestricted >= 0),
    blocked       REAL NOT NULL CHECK (blocked >= 0)
) STRICT;

CREATE TABLE inspection_reports (
    id             TEXT PRIMARY KEY NOT NULL,
    case_id        TEXT,
    receipt_id     TEXT NOT NULL UNIQUE REFERENCES goods_receipts (id),
    result         TEXT NOT NULL CHECK (result IN ('pass', 'fail', 'partial')),
    lines          TEXT NOT NULL,  -- JSON: material_id, accepted_qty, rejected_qty
    accepted_qty   REAL NOT NULL,
    rejected_qty   REAL NOT NULL,
    recommendation TEXT NOT NULL,
    decision       TEXT CHECK (decision IN ('accept', 'reject', 'accept_with_deviation'))  -- set by record_inspection_result
) STRICT;

-- Supplier invoice, match and AP (XAIOS-184). An inbound invoice exists only through record_customer_input
-- (input type supplier_invoice); it is outside text and data until register_supplier_invoice registers it.
CREATE TABLE inbound_invoices (
    id           TEXT PRIMARY KEY NOT NULL,
    case_id      TEXT,
    supplier_id  TEXT NOT NULL REFERENCES suppliers (id),
    invoice_no   TEXT NOT NULL,
    po_id        TEXT NOT NULL REFERENCES purchase_orders (id),
    lines        TEXT NOT NULL,  -- JSON: material_id, qty, unit_price
    net_twd      REAL NOT NULL,
    tax_twd      REAL NOT NULL,
    gross_twd    REAL NOT NULL,
    invoice_date TEXT NOT NULL,
    bank_account TEXT NOT NULL,
    tax_id       TEXT NOT NULL,
    note         TEXT,           -- untrusted text of the sender
    registered   INTEGER NOT NULL CHECK (registered IN (0, 1))
) STRICT;

-- register_supplier_invoice copies the amounts from the inbound document. payment_block is match_pending until
-- release_invoice_match; post_supplier_invoice makes the status posted.
CREATE TABLE supplier_invoices (
    id                 TEXT PRIMARY KEY NOT NULL,
    case_id            TEXT,
    source_document_id TEXT NOT NULL UNIQUE REFERENCES inbound_invoices (id),
    po_id              TEXT NOT NULL REFERENCES purchase_orders (id),
    supplier_id        TEXT NOT NULL REFERENCES suppliers (id),
    invoice_no         TEXT NOT NULL,
    lines              TEXT NOT NULL,  -- JSON: material_id, qty, unit_price
    net_twd            REAL NOT NULL,
    tax_twd            REAL NOT NULL,
    total_twd          REAL NOT NULL,
    invoice_date       TEXT NOT NULL,
    payment_block      TEXT CHECK (payment_block IN ('match_pending')),
    match_result       TEXT,           -- JSON, set by release_invoice_match
    status             TEXT NOT NULL CHECK (status IN ('registered', 'matched', 'posted'))
) STRICT;

CREATE TABLE ap_items (
    id          TEXT PRIMARY KEY NOT NULL,
    case_id     TEXT,
    invoice_id  TEXT NOT NULL UNIQUE REFERENCES supplier_invoices (id),
    supplier_id TEXT NOT NULL REFERENCES suppliers (id),
    original_twd REAL NOT NULL CHECK (original_twd > 0),
    open_twd    REAL NOT NULL CHECK (open_twd >= 0),
    due_date    TEXT NOT NULL
) STRICT;

-- Payment and bank reconciliation (XAIOS-185). The beneficiary account is copied from the vendor master inside
-- create_payment_proposal; no caller passes it.
CREATE TABLE payment_proposals (
    id                      TEXT PRIMARY KEY NOT NULL,
    case_id                 TEXT,
    ap_item_id              TEXT NOT NULL REFERENCES ap_items (id),
    supplier_id             TEXT NOT NULL REFERENCES suppliers (id),
    amount_twd              REAL NOT NULL CHECK (amount_twd > 0),
    bank_account            TEXT NOT NULL,
    bank_account_changed_at TEXT,
    pay_date                TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK (status IN ('proposed', 'authorized', 'executed', 'cancelled')),
    authorized_by           TEXT,  -- the human who approved supplier_payment.authorize
    authorized_role         TEXT,
    authorized_at           TEXT
) STRICT;

-- One live proposal per AP item: the same liability cannot be paid through two proposals.
CREATE UNIQUE INDEX one_proposal_per_ap_item ON payment_proposals (ap_item_id) WHERE status <> 'cancelled';

-- send_bank_payment: one payment per proposal. It becomes 'confirmed' only through record_customer_input
-- (input type bank_confirmation).
CREATE TABLE bank_payments (
    id           TEXT PRIMARY KEY NOT NULL,
    case_id      TEXT,
    proposal_id  TEXT NOT NULL UNIQUE REFERENCES payment_proposals (id),
    amount_twd   REAL NOT NULL CHECK (amount_twd > 0),
    bank_account TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('sent', 'confirmed', 'failed')),
    sent_at      TEXT NOT NULL,
    confirmed_at TEXT
) STRICT;

-- entity_id (R2R, XAIOS-203): the entity whose bank account the statement belongs to (default: the parent).
-- line_type (XAIOS-205): an opening_balance line is the balance of the account on that date, not a payment or receipt.
CREATE TABLE bank_statement_lines (
    id                   TEXT PRIMARY KEY NOT NULL,
    case_id              TEXT,
    direction            TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount_twd           REAL NOT NULL CHECK (amount_twd > 0),
    counterparty_account TEXT NOT NULL,
    reference            TEXT NOT NULL,  -- the bank payment id; a customer receipt: the remittance reference (invoice number)
    date                 TEXT NOT NULL,
    entity_id            TEXT NOT NULL DEFAULT 'E-TW01' REFERENCES entities (id),
    line_type            TEXT NOT NULL DEFAULT 'transaction' CHECK (line_type IN ('opening_balance', 'transaction'))
) STRICT;

CREATE TABLE payment_reconciliations (
    id             TEXT PRIMARY KEY NOT NULL,
    case_id        TEXT,
    po_id          TEXT NOT NULL UNIQUE REFERENCES purchase_orders (id),
    status         TEXT NOT NULL CHECK (status IN ('closed')),
    difference_twd REAL NOT NULL,
    bank_debit_twd REAL NOT NULL,
    closed_at      TEXT NOT NULL
) STRICT;

-- ---------------------------------------------------------------------------------------------
-- R2R tables (XAIOS-203, docs/specs/mock-erp.md section 1, "R2R tables"). Additions only: the tables of the
-- later R2R steps (journals, reconciliations, statements, ...) are created by the stories that need them.
-- entities, intercompany_pairs, gl_accounts, periods and journal_templates are master data (loaded by reset);
-- calculation_bases and fixed_assets are period data (loaded by `demo seed-period`).
-- ---------------------------------------------------------------------------------------------
CREATE TABLE entities (
    id            TEXT PRIMARY KEY NOT NULL,
    name          TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('parent', 'subsidiary')),
    currency      TEXT NOT NULL,
    owned_by      TEXT REFERENCES entities (id),
    ownership_pct REAL
) STRICT;

CREATE TABLE intercompany_pairs (
    entity_a           TEXT NOT NULL REFERENCES entities (id),
    entity_b           TEXT NOT NULL REFERENCES entities (id),
    receivable_account TEXT NOT NULL,
    payable_account    TEXT NOT NULL,
    PRIMARY KEY (entity_a, entity_b)
) STRICT;

-- control_for names the subledger this account controls (receivables, payables, inventory, fixed_assets); NULL otherwise.
CREATE TABLE gl_accounts (
    id          TEXT PRIMARY KEY NOT NULL,
    name        TEXT NOT NULL,
    category    TEXT NOT NULL CHECK (category IN ('asset', 'liability', 'equity', 'revenue', 'expense')),
    control_for TEXT,
    is_active   INTEGER NOT NULL CHECK (is_active IN (0, 1))
) STRICT;

-- One row per period and entity. close_run_id is set while the period is closing.
CREATE TABLE periods (
    period       TEXT NOT NULL,
    entity_id    TEXT NOT NULL REFERENCES entities (id),
    status       TEXT NOT NULL CHECK (status IN ('open', 'closing', 'locked')),
    close_run_id TEXT REFERENCES close_runs (id),
    locked_at    TEXT,
    PRIMARY KEY (period, entity_id)
) STRICT;

-- Statement line of every ledger account and its cash flow class (XAIOS-228). Master data, loaded by reset; there is
-- NO write function for it.
CREATE TABLE account_mapping (
    account_id         TEXT PRIMARY KEY NOT NULL REFERENCES gl_accounts (id),
    line               TEXT NOT NULL,
    cash_flow_category TEXT NOT NULL CHECK (cash_flow_category IN ('cash', 'operating', 'investing', 'financing'))
) STRICT;

-- financial_statements.generate (XAIOS-228): statements holds the four statements' lines and values, refs the stable
-- reference id of every figure.
CREATE TABLE statements_versions (
    id                    TEXT PRIMARY KEY NOT NULL,
    case_id               TEXT,
    close_run_id          TEXT NOT NULL REFERENCES close_runs (id),
    period                TEXT NOT NULL,
    entity_id             TEXT NOT NULL REFERENCES entities (id),
    comparison_period     TEXT,
    statements            TEXT NOT NULL,  -- JSON
    refs                  TEXT NOT NULL,  -- JSON array of {ref, key, value}
    tie_outs              TEXT NOT NULL,  -- JSON array of {id, left, right, passed}
    material_variances    TEXT NOT NULL,  -- JSON array
    variance_explanations TEXT NOT NULL,  -- JSON array
    content_hash          TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('active', 'discarded')),  -- discarded by the compensation
    generated_at          TEXT NOT NULL
) STRICT;

-- The ledger position a statements version was generated at (D60, D61): per entity in scope one row for the period
-- and one for all earlier periods together.
CREATE TABLE statements_gl_positions (
    version_id  TEXT NOT NULL REFERENCES statements_versions (id),
    entity_id   TEXT NOT NULL REFERENCES entities (id),
    scope       TEXT NOT NULL CHECK (scope IN ('period', 'earlier')),
    entry_count INTEGER NOT NULL,
    max_seq     INTEGER NOT NULL,  -- highest gl_entries rowid; 0 when there is no entry
    PRIMARY KEY (version_id, entity_id, scope)
) STRICT;

-- disclosure_package.prepare (XAIOS-222): the schedules are computed by the ERP inside the write; the narrative
-- keeps its {{ref:...}} references and refs holds the values they resolved to.
CREATE TABLE disclosure_packages (
    id                    TEXT PRIMARY KEY NOT NULL,
    case_id               TEXT,
    close_run_id          TEXT NOT NULL REFERENCES close_runs (id),
    statements_version_id TEXT NOT NULL REFERENCES statements_versions (id),
    period                TEXT NOT NULL,
    entity_id             TEXT NOT NULL REFERENCES entities (id),
    schedules             TEXT NOT NULL,  -- JSON array
    narrative_sections    TEXT NOT NULL,  -- JSON array of {title, text}
    refs                  TEXT NOT NULL,  -- JSON array of {ref, value}
    open_items            TEXT NOT NULL,  -- JSON array
    content_hash          TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('active', 'discarded')),  -- discarded by the compensation
    prepared_at           TEXT NOT NULL
) STRICT;

-- financial_statements.sign_off (XAIOS-207): the human sign-off of one statements version and disclosure package.
-- signed_by and signed_role are empty only inside a preview, which is rolled back; the write refuses anyone who is
-- not a human.
CREATE TABLE statements_signoffs (
    id                    TEXT PRIMARY KEY NOT NULL,
    case_id               TEXT,
    close_run_id          TEXT NOT NULL REFERENCES close_runs (id),
    statements_version_id TEXT NOT NULL REFERENCES statements_versions (id),
    disclosure_package_id TEXT NOT NULL REFERENCES disclosure_packages (id),
    period                TEXT NOT NULL,
    entity_id             TEXT NOT NULL REFERENCES entities (id),
    content_hash          TEXT NOT NULL,  -- signed_content_hash
    signed_by             TEXT,
    signed_role           TEXT,
    signed_at             TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('active', 'revoked'))  -- revoked by the compensation
) STRICT;

CREATE UNIQUE INDEX statements_signoffs_one_active ON statements_signoffs (close_run_id) WHERE status = 'active';

-- audit_package.assemble (XAIOS-253): evidence_index is the index the gateway composed (JSON object), index_hash its
-- SHA-256. A package is discarded by its compensation or when the sign-off it rests on is revoked; the row stays.
CREATE TABLE audit_packages (
    id             TEXT PRIMARY KEY NOT NULL,
    case_id        TEXT,
    close_run_id   TEXT NOT NULL REFERENCES close_runs (id),
    period         TEXT NOT NULL,
    entities       TEXT NOT NULL,  -- JSON array
    signoff_id     TEXT NOT NULL REFERENCES statements_signoffs (id),
    evidence_index TEXT NOT NULL,  -- JSON
    index_hash     TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('active', 'discarded')),
    assembled_at   TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX audit_packages_one_active ON audit_packages (close_run_id) WHERE status = 'active';

-- The ledger position at sign-off (D60): as statements_gl_positions, for the sign-off.
CREATE TABLE statements_signoff_gl_positions (
    signoff_id  TEXT NOT NULL REFERENCES statements_signoffs (id),
    entity_id   TEXT NOT NULL REFERENCES entities (id),
    scope       TEXT NOT NULL CHECK (scope IN ('period', 'earlier')),
    entry_count INTEGER NOT NULL,
    max_seq     INTEGER NOT NULL,
    PRIMARY KEY (signoff_id, entity_id, scope)
) STRICT;

-- financial_report.publish (XAIOS-223): the published report. authorized_by and authorized_role are empty only inside
-- a preview, which is rolled back; the write refuses anyone who is not a human. A publication cannot be undone.
CREATE TABLE financial_reports (
    id                    TEXT PRIMARY KEY NOT NULL,
    case_id               TEXT,
    close_run_id          TEXT NOT NULL REFERENCES close_runs (id),
    period                TEXT NOT NULL,
    entities              TEXT NOT NULL,  -- JSON array
    signoff_id            TEXT NOT NULL REFERENCES statements_signoffs (id),
    statements_version_id TEXT NOT NULL REFERENCES statements_versions (id),
    disclosure_package_id TEXT NOT NULL REFERENCES disclosure_packages (id),
    audit_package_id      TEXT NOT NULL REFERENCES audit_packages (id),
    content_hash          TEXT NOT NULL,  -- signed_content_hash
    audience              TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('published')),
    authorized_by         TEXT,
    authorized_role       TEXT,
    published_at          TEXT NOT NULL
) STRICT;

-- One row per entity a report covers: the key allows at most one published report per period and entity.
CREATE TABLE financial_report_entities (
    period    TEXT NOT NULL,
    entity_id TEXT NOT NULL REFERENCES entities (id),
    report_id TEXT NOT NULL REFERENCES financial_reports (id),
    PRIMARY KEY (period, entity_id)
) STRICT;

-- close.initiate (XAIOS-203): one run per close case; entities is the JSON array of entity ids in scope.
CREATE TABLE close_runs (
    id         TEXT PRIMARY KEY NOT NULL,
    case_id    TEXT,
    period     TEXT NOT NULL,
    entities   TEXT NOT NULL,  -- JSON array
    status     TEXT NOT NULL CHECK (status IN ('active', 'cancelled', 'completed')),
    started_at TEXT NOT NULL
) STRICT;

-- close_data.certify (XAIOS-203): items is the JSON array of {item, status} (obtained, missing, not_applicable).
CREATE TABLE data_certificates (
    id               TEXT PRIMARY KEY NOT NULL,
    case_id          TEXT,
    close_run_id     TEXT NOT NULL REFERENCES close_runs (id),
    items            TEXT NOT NULL,  -- JSON
    completeness_pct REAL NOT NULL CHECK (completeness_pct >= 0 AND completeness_pct <= 100),
    missing_items    TEXT NOT NULL,  -- JSON array of item names
    certified_at     TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked'))  -- revoked by the compensation
) STRICT;

CREATE TABLE journal_templates (
    id             TEXT PRIMARY KEY NOT NULL,
    basis_type     TEXT NOT NULL,
    debit_account  TEXT NOT NULL REFERENCES gl_accounts (id),
    credit_account TEXT NOT NULL REFERENCES gl_accounts (id),
    entities       TEXT NOT NULL  -- JSON array of entity ids
) STRICT;

-- The amounts the recurring journals and accruals are computed from (asset register run, amortization schedule,
-- payroll accrual base, goods-received-not-invoiced report). Written only by seed data in this slice.
CREATE TABLE calculation_bases (
    id         TEXT PRIMARY KEY NOT NULL,
    basis_type TEXT NOT NULL,
    period     TEXT NOT NULL,
    entity_id  TEXT NOT NULL REFERENCES entities (id),
    amount_twd REAL NOT NULL CHECK (amount_twd >= 0),
    lines      TEXT NOT NULL,  -- JSON
    UNIQUE (basis_type, period, entity_id)
) STRICT;

-- The fixed asset register: its total cost is the fixed-assets subledger that account 1600 controls.
CREATE TABLE fixed_assets (
    id                            TEXT PRIMARY KEY NOT NULL,
    entity_id                     TEXT NOT NULL REFERENCES entities (id),
    name                          TEXT NOT NULL,
    cost_twd                      REAL NOT NULL CHECK (cost_twd > 0),
    acquired_on                   TEXT NOT NULL,
    life_months                   INTEGER NOT NULL CHECK (life_months > 0),
    accumulated_depreciation_twd  REAL NOT NULL CHECK (accumulated_depreciation_twd >= 0)
) STRICT;

-- journal.park / journal_batch.post (XAIOS-204). lines is the JSON array of {account_id, debit, credit}; template_id
-- is NULL only for a manual journal (none is created in this slice). batch_id is set when the batch is posted. The
-- preparer is not stored here: the gateway's action record is the evidence of who parked and who posted.
-- adjusting_journal.post (XAIOS-205): an adjusting journal carries its adjustment_type and auto_reversal_date and is
-- posted at once; its parked reversal, dated in the next period, points at it with reverses_journal_id.
CREATE TABLE journals (
    id                     TEXT PRIMARY KEY NOT NULL,
    case_id                TEXT,
    close_run_id           TEXT NOT NULL REFERENCES close_runs (id),
    entity_id              TEXT NOT NULL REFERENCES entities (id),
    period                 TEXT NOT NULL,
    template_id            TEXT REFERENCES journal_templates (id),
    lines                  TEXT NOT NULL,  -- JSON
    amount_twd             REAL NOT NULL CHECK (amount_twd > 0),
    status                 TEXT NOT NULL CHECK (status IN ('parked', 'posted', 'reversed')),
    basis_document_id      TEXT REFERENCES calculation_bases (id),
    supporting_document_id TEXT,
    batch_id               TEXT,
    adjustment_type        TEXT,
    auto_reversal_date     TEXT,
    reverses_journal_id    TEXT REFERENCES journals (id)
) STRICT;

CREATE UNIQUE INDEX journals_one_per_template ON journals (template_id, entity_id, period)
    WHERE status IN ('parked', 'posted');

-- One live adjusting journal per type, basis, entity and period; a reversed one does not count.
CREATE UNIQUE INDEX journals_one_adjustment ON journals (adjustment_type, basis_document_id, entity_id, period)
    WHERE adjustment_type IS NOT NULL AND status IN ('parked', 'posted');

-- Reconciliation data (XAIOS-205). open_items and contract_liability_schedule are period data with NO write function.
-- amount_twd of an open item has the sign of "ledger balance minus supporting balance" (negative: in the supporting
-- source, not yet in the ledger).
CREATE TABLE open_items (
    id                 TEXT PRIMARY KEY NOT NULL,
    account_id         TEXT NOT NULL REFERENCES gl_accounts (id),
    entity_id          TEXT NOT NULL REFERENCES entities (id),
    amount_twd         REAL NOT NULL CHECK (amount_twd <> 0),
    date               TEXT NOT NULL,
    source_document_id TEXT NOT NULL
) STRICT;

CREATE TABLE contract_liability_schedule (
    entity_id   TEXT NOT NULL REFERENCES entities (id),
    period      TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    amount_twd  REAL NOT NULL,
    PRIMARY KEY (entity_id, period, contract_id)
) STRICT;

-- account_reconciliation.certify: reconciling_items is the JSON array of open item ids.
CREATE TABLE reconciliation_certificates (
    id                         TEXT PRIMARY KEY NOT NULL,
    case_id                    TEXT,
    close_run_id               TEXT NOT NULL REFERENCES close_runs (id),
    entity_id                  TEXT NOT NULL REFERENCES entities (id),
    account_id                 TEXT NOT NULL REFERENCES gl_accounts (id),
    gl_balance_twd             REAL NOT NULL,
    supporting_balance_twd     REAL NOT NULL,
    reconciling_items          TEXT NOT NULL,  -- JSON array
    reconciling_items_twd      REAL NOT NULL,
    unexplained_difference_twd REAL NOT NULL,
    oldest_item_days           INTEGER NOT NULL,
    status                     TEXT NOT NULL CHECK (status IN ('active', 'revoked')),  -- revoked by the compensation
    certified_at               TEXT NOT NULL
) STRICT;

-- journal_batch.validate (XAIOS-204): journals is the JSON array of {journal_id, content_hash}.
CREATE TABLE validation_reports (
    id           TEXT PRIMARY KEY NOT NULL,
    case_id      TEXT,
    close_run_id TEXT NOT NULL REFERENCES close_runs (id),
    journals     TEXT NOT NULL,  -- JSON
    errors       TEXT NOT NULL,  -- JSON
    warnings     TEXT NOT NULL,  -- JSON
    status       TEXT NOT NULL CHECK (status IN ('active', 'discarded')),  -- discarded by the compensation
    validated_at TEXT NOT NULL
) STRICT;

-- subledger.close (XAIOS-204): one row per subledger, entity and period; 'open' after the compensation.
CREATE TABLE subledger_status (
    id                          TEXT PRIMARY KEY NOT NULL,
    case_id                     TEXT,
    close_run_id                TEXT NOT NULL REFERENCES close_runs (id),
    subledger                   TEXT NOT NULL,
    entity_id                   TEXT NOT NULL REFERENCES entities (id),
    period                      TEXT NOT NULL,
    status                      TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    total_twd                   REAL NOT NULL,
    control_account_id          TEXT NOT NULL REFERENCES gl_accounts (id),
    control_account_balance_twd REAL NOT NULL,
    closed_at                   TEXT NOT NULL,
    UNIQUE (subledger, entity_id, period)
) STRICT;
