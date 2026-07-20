-- ============================================================
-- Banking Migration (Chase CSV import)
-- Creates: bank_import_batches, bank_transactions
-- Adds:    FKs from payments/bills to bank_transactions
-- Seeds:   banking permissions (granted to accounting)
-- ============================================================

BEGIN;

-- ── 1. bank_import_batches ──────────────────────────────────
CREATE TABLE IF NOT EXISTS bank_import_batches (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID        NOT NULL REFERENCES tenants(id),
    filename        TEXT        NOT NULL,
    source          TEXT        NOT NULL DEFAULT 'folder'
                            CHECK (source IN ('folder','upload')),
    row_count       INTEGER     NOT NULL DEFAULT 0,
    inserted_count  INTEGER     NOT NULL DEFAULT 0,
    duplicate_count INTEGER     NOT NULL DEFAULT 0,
    imported_by     UUID        REFERENCES users(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bank_batches_tenant ON bank_import_batches (tenant_id);

-- ── 2. bank_transactions ────────────────────────────────────
CREATE TABLE IF NOT EXISTS bank_transactions (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID        NOT NULL REFERENCES tenants(id),
    account_label   TEXT        NOT NULL,          -- e.g. 'chase-9831' from filename
    details         TEXT,                          -- Chase col: DEBIT/CREDIT/CHECK/DSLIP
    posting_date    DATE        NOT NULL,
    description     TEXT        NOT NULL,
    amount          NUMERIC(12,2) NOT NULL,        -- negative = money out
    txn_type        TEXT,                          -- Chase 'Type': ACH_DEBIT, CHECK_PAID...
    balance         NUMERIC(12,2),
    check_number    TEXT,
    import_hash     TEXT        NOT NULL,
    import_batch_id UUID        REFERENCES bank_import_batches(id) ON DELETE SET NULL,
    review_status   TEXT        NOT NULL DEFAULT 'unreviewed'
                            CHECK (review_status IN ('unreviewed','categorized','ignored')),
    match_type      TEXT        CHECK (match_type IN
                            ('expense','invoice_payment','driver_pay','transfer','owner_draw','other')),
    matched_bill_id       UUID  REFERENCES bills(id)    ON DELETE SET NULL,
    matched_payment_id    UUID  REFERENCES payments(id) ON DELETE SET NULL,
    matched_settlement_id UUID,                    -- FK added by migrate_drivers.sql
    category_id     UUID        REFERENCES expense_categories(id) ON DELETE SET NULL,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, import_hash)
);

CREATE INDEX IF NOT EXISTS idx_bank_txn_tenant  ON bank_transactions (tenant_id);
CREATE INDEX IF NOT EXISTS idx_bank_txn_date    ON bank_transactions (posting_date);
CREATE INDEX IF NOT EXISTS idx_bank_txn_status  ON bank_transactions (review_status);

-- ── 3. link payments and bills back to bank transactions ────
ALTER TABLE payments DROP CONSTRAINT IF EXISTS fk_payments_bank_txn;
ALTER TABLE payments ADD CONSTRAINT fk_payments_bank_txn
    FOREIGN KEY (bank_transaction_id) REFERENCES bank_transactions(id) ON DELETE SET NULL;

ALTER TABLE bills DROP CONSTRAINT IF EXISTS fk_bills_bank_txn;
ALTER TABLE bills ADD CONSTRAINT fk_bills_bank_txn
    FOREIGN KEY (bank_transaction_id) REFERENCES bank_transactions(id) ON DELETE SET NULL;

-- ── 4. permissions ──────────────────────────────────────────
INSERT INTO permissions (resource, action, description) VALUES
    ('banking', 'read',  'View bank transactions'),
    ('banking', 'write', 'Import and categorize bank transactions')
ON CONFLICT (resource, action) DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'accounting', id FROM permissions WHERE resource = 'banking'
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'viewer', id FROM permissions WHERE resource = 'banking' AND action = 'read'
ON CONFLICT DO NOTHING;

COMMIT;
