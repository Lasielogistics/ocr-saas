-- ============================================================
-- Expenses / AP Migration
-- Creates: vendors, expense_categories, bills
-- Seeds:   default trucking expense categories,
--          vendors/expenses permissions (granted to accounting)
-- ============================================================

BEGIN;

-- ── 1. vendors ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS vendors (
    id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  UUID        NOT NULL REFERENCES tenants(id),
    name       TEXT        NOT NULL,
    email      TEXT,
    phone      TEXT,
    address    TEXT,
    notes      TEXT,
    is_active  BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name)
);

CREATE INDEX IF NOT EXISTS idx_vendors_tenant ON vendors (tenant_id);

CREATE TRIGGER vendors_updated_at
    BEFORE UPDATE ON vendors
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ── 2. expense_categories ───────────────────────────────────
CREATE TABLE IF NOT EXISTS expense_categories (
    id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  UUID        NOT NULL REFERENCES tenants(id),
    name       TEXT        NOT NULL,
    is_active  BOOLEAN     NOT NULL DEFAULT TRUE,
    sort_order INTEGER     NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name)
);

INSERT INTO expense_categories (tenant_id, name, sort_order) VALUES
    ('00000000-0000-0000-0000-000000000001', 'Fuel',                  1),
    ('00000000-0000-0000-0000-000000000001', 'Insurance',             2),
    ('00000000-0000-0000-0000-000000000001', 'Maintenance & Repairs', 3),
    ('00000000-0000-0000-0000-000000000001', 'Tolls',                 4),
    ('00000000-0000-0000-0000-000000000001', 'Chassis Rental',        5),
    ('00000000-0000-0000-0000-000000000001', 'Truck Payment',         6),
    ('00000000-0000-0000-0000-000000000001', 'Permits & Licenses',    7),
    ('00000000-0000-0000-0000-000000000001', 'Driver Pay',            8),
    ('00000000-0000-0000-0000-000000000001', 'Office & Software',     9),
    ('00000000-0000-0000-0000-000000000001', 'Bank Fees',            10),
    ('00000000-0000-0000-0000-000000000001', 'Taxes',                11),
    ('00000000-0000-0000-0000-000000000001', 'Other',                12)
ON CONFLICT (tenant_id, name) DO NOTHING;

-- ── 3. bills ────────────────────────────────────────────────
-- bill_type 'bill'    = has a due date, sits in AP until paid
-- bill_type 'expense' = an already-incurred/paid cost
CREATE TABLE IF NOT EXISTS bills (
    id                  UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           UUID        NOT NULL REFERENCES tenants(id),
    vendor_id           UUID        REFERENCES vendors(id) ON DELETE SET NULL,
    category_id         UUID        REFERENCES expense_categories(id) ON DELETE SET NULL,
    bill_type           TEXT        NOT NULL DEFAULT 'expense'
                                CHECK (bill_type IN ('bill','expense')),
    bill_date           DATE        NOT NULL,
    due_date            DATE,
    amount              NUMERIC(12,2) NOT NULL CHECK (amount >= 0),
    status              TEXT        NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open','paid','voided')),
    paid_date           DATE,
    payment_method      TEXT,
    reference           TEXT,
    memo                TEXT,
    bank_transaction_id UUID,      -- FK added by migrate_banking.sql
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bills_tenant   ON bills (tenant_id);
CREATE INDEX IF NOT EXISTS idx_bills_vendor   ON bills (vendor_id);
CREATE INDEX IF NOT EXISTS idx_bills_category ON bills (category_id);
CREATE INDEX IF NOT EXISTS idx_bills_status   ON bills (status);
CREATE INDEX IF NOT EXISTS idx_bills_date     ON bills (bill_date);

CREATE TRIGGER bills_updated_at
    BEFORE UPDATE ON bills
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ── 4. permissions ──────────────────────────────────────────
INSERT INTO permissions (resource, action, description) VALUES
    ('vendors',  'read',   'View vendors'),
    ('vendors',  'write',  'Create and edit vendors'),
    ('vendors',  'delete', 'Delete vendors'),
    ('expenses', 'read',   'View bills and expenses'),
    ('expenses', 'write',  'Create and edit bills and expenses'),
    ('expenses', 'delete', 'Delete bills and expenses')
ON CONFLICT (resource, action) DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'accounting', id FROM permissions WHERE resource IN ('vendors','expenses')
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'viewer', id FROM permissions WHERE resource IN ('vendors','expenses') AND action = 'read'
ON CONFLICT DO NOTHING;

COMMIT;
