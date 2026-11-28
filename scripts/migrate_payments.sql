-- ============================================================
-- Payments / AR Migration
-- Creates: payments, payment_applications, invoice_balances view
-- Adds:    'partial' invoice status, 'partial'/'payment' events
-- Seeds:   payments permissions (granted to accounting)
-- ============================================================

BEGIN;

-- ── 1. payments ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS payments (
    id                UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         UUID        NOT NULL REFERENCES tenants(id),
    client_account_id UUID        REFERENCES client_accounts(id) ON DELETE SET NULL,
    payment_date      DATE        NOT NULL,
    amount            NUMERIC(12,2) NOT NULL CHECK (amount > 0),
    method            TEXT        NOT NULL DEFAULT 'check'
                              CHECK (method IN ('check','ach','wire','zelle','cash','other')),
    reference         TEXT,       -- check #, ACH trace, Zelle confirmation
    memo              TEXT,
    bank_transaction_id UUID,     -- FK added by migrate_banking.sql
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_payments_tenant  ON payments (tenant_id);
CREATE INDEX IF NOT EXISTS idx_payments_account ON payments (client_account_id);
CREATE INDEX IF NOT EXISTS idx_payments_date    ON payments (payment_date);

CREATE TRIGGER payments_updated_at
    BEFORE UPDATE ON payments
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ── 2. payment_applications ─────────────────────────────────
-- One payment can cover many invoices; one invoice can take
-- several partial payments.
CREATE TABLE IF NOT EXISTS payment_applications (
    id             UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    payment_id     UUID        NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
    invoice_id     UUID        NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    amount_applied NUMERIC(12,2) NOT NULL CHECK (amount_applied > 0),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_pay_apps_payment ON payment_applications (payment_id);
CREATE INDEX IF NOT EXISTS idx_pay_apps_invoice ON payment_applications (invoice_id);

-- ── 3. allow 'partial' invoice status + payment events ──────
ALTER TABLE invoices DROP CONSTRAINT IF EXISTS invoices_status_check;
ALTER TABLE invoices ADD CONSTRAINT invoices_status_check
    CHECK (status IN ('draft','sent','partial','paid','overdue','voided'));

ALTER TABLE invoice_events DROP CONSTRAINT IF EXISTS invoice_events_event_type_check;
ALTER TABLE invoice_events ADD CONSTRAINT invoice_events_event_type_check
    CHECK (event_type IN ('created','sent','partial','paid','overdue','voided','payment'));

-- ── 4. invoice_balances view ────────────────────────────────
CREATE OR REPLACE VIEW invoice_balances AS
SELECT i.id AS invoice_id,
       i.subtotal,
       COALESCE(SUM(pa.amount_applied), 0)              AS amount_paid,
       i.subtotal - COALESCE(SUM(pa.amount_applied), 0) AS balance_due
FROM invoices i
LEFT JOIN payment_applications pa ON pa.invoice_id = i.id
GROUP BY i.id, i.subtotal;

-- ── 5. permissions ──────────────────────────────────────────
INSERT INTO permissions (resource, action, description) VALUES
    ('payments', 'read',   'View payments'),
    ('payments', 'write',  'Record and edit payments'),
    ('payments', 'delete', 'Delete payments')
ON CONFLICT (resource, action) DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'accounting', id FROM permissions WHERE resource = 'payments'
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'viewer', id FROM permissions WHERE resource = 'payments' AND action = 'read'
ON CONFLICT DO NOTHING;

COMMIT;
