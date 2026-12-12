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
    status       TEXT NOT NULL CHECK (status IN ('issued')),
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

-- One row per journal line; the lines of one entry_no must balance (write_framework self-check).
CREATE TABLE gl_entries (
    entry_no     TEXT NOT NULL,
    case_id      TEXT,
    period       TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    debit        REAL NOT NULL CHECK (debit >= 0),
    credit       REAL NOT NULL CHECK (credit >= 0),
    reference_id TEXT
) STRICT;

CREATE TABLE outbox (
    id                  TEXT PRIMARY KEY NOT NULL,
    case_id             TEXT,
    customer_id         TEXT NOT NULL REFERENCES customers (id),
    recipient           TEXT,
    template            TEXT,
    content             TEXT,
    related_document_id TEXT,
    status              TEXT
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

-- reconciliation.close (XAIOS-154): one reconciliation per order; the difference is the gateway's derived fact.
CREATE TABLE reconciliations (
    id             TEXT PRIMARY KEY NOT NULL,
    order_id       TEXT NOT NULL UNIQUE REFERENCES sales_orders (id),
    case_id        TEXT,
    status         TEXT NOT NULL CHECK (status IN ('closed')),
    difference_twd REAL NOT NULL,
    closed_at      TEXT NOT NULL
) STRICT;

-- report.publish (XAIOS-160): one published revenue report per period; the total is the gateway's derived fact.
CREATE TABLE revenue_reports (
    id        TEXT PRIMARY KEY NOT NULL,
    period    TEXT NOT NULL UNIQUE,
    case_id   TEXT,
    total_twd REAL NOT NULL,
    status    TEXT NOT NULL CHECK (status IN ('published')),
    published_at TEXT NOT NULL
) STRICT;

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
