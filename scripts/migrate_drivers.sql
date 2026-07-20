-- ============================================================
-- Driver Settlements Migration
-- Creates: drivers, driver_loads, settlements, settlement_adjustments
-- Creates: get_next_settlement_number()
-- Adds:    FK from bank_transactions.matched_settlement_id
-- Seeds:   drivers/settlements permissions (granted to accounting)
-- ============================================================

BEGIN;

-- ── 1. drivers ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS drivers (
    id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  UUID        NOT NULL REFERENCES tenants(id),
    name       TEXT        NOT NULL,
    phone      TEXT,
    email      TEXT,
    pay_type   TEXT        NOT NULL DEFAULT 'flat_per_container'
                       CHECK (pay_type IN ('flat_per_container','percentage','per_load')),
    pay_rate   NUMERIC(12,4) NOT NULL DEFAULT 0,  -- $/container, fraction (0.30), or $/load
    is_active  BOOLEAN     NOT NULL DEFAULT TRUE,
    notes      TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name)
);

CREATE INDEX IF NOT EXISTS idx_drivers_tenant ON drivers (tenant_id);

CREATE TRIGGER drivers_updated_at
    BEFORE UPDATE ON drivers
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ── 2. driver_loads ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS driver_loads (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     UUID        NOT NULL REFERENCES tenants(id),
    driver_id     UUID        NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    container_id  UUID        REFERENCES containers(id) ON DELETE SET NULL,
    invoice_id    UUID        REFERENCES invoices(id) ON DELETE SET NULL,
    work_date     DATE        NOT NULL,
    description   TEXT,
    gross_amount  NUMERIC(12,2),           -- linehaul revenue (for % drivers)
    pay_amount    NUMERIC(12,2) NOT NULL,  -- computed at entry, editable until settled
    settlement_id UUID,                    -- set when attached to a settlement
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_driver_loads_tenant     ON driver_loads (tenant_id);
CREATE INDEX IF NOT EXISTS idx_driver_loads_driver     ON driver_loads (driver_id);
CREATE INDEX IF NOT EXISTS idx_driver_loads_settlement ON driver_loads (settlement_id);

-- ── 3. settlements ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS settlements (
    id                  UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           UUID        NOT NULL REFERENCES tenants(id),
    driver_id           UUID        NOT NULL REFERENCES drivers(id),
    settlement_number   TEXT        NOT NULL UNIQUE,   -- SET-1001, SET-1002...
    settlement_number_int INTEGER   NOT NULL UNIQUE,
    period_start        DATE        NOT NULL,
    period_end          DATE        NOT NULL,
    status              TEXT        NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open','finalized','paid')),
    total_pay           NUMERIC(12,2) NOT NULL DEFAULT 0,
    paid_date           DATE,
    payment_reference   TEXT,
    bank_transaction_id UUID        REFERENCES bank_transactions(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_settlements_tenant ON settlements (tenant_id);
CREATE INDEX IF NOT EXISTS idx_settlements_driver ON settlements (driver_id);

CREATE TRIGGER settlements_updated_at
    BEFORE UPDATE ON settlements
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

ALTER TABLE driver_loads DROP CONSTRAINT IF EXISTS fk_driver_loads_settlement;
ALTER TABLE driver_loads ADD CONSTRAINT fk_driver_loads_settlement
    FOREIGN KEY (settlement_id) REFERENCES settlements(id) ON DELETE SET NULL;

-- ── 4. settlement_adjustments ───────────────────────────────
-- Signed amounts: advances/deductions negative, bonuses positive
CREATE TABLE IF NOT EXISTS settlement_adjustments (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    settlement_id UUID        NOT NULL REFERENCES settlements(id) ON DELETE CASCADE,
    description   TEXT        NOT NULL,
    amount        NUMERIC(12,2) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_settle_adj_settlement ON settlement_adjustments (settlement_id);

-- ── 5. sequence function ────────────────────────────────────
CREATE OR REPLACE FUNCTION get_next_settlement_number()
RETURNS INTEGER
LANGUAGE plpgsql
AS $$
DECLARE
    next_val INTEGER;
BEGIN
    SELECT COALESCE(MAX(settlement_number_int), 1000) + 1
    INTO next_val
    FROM settlements;
    RETURN next_val;
END;
$$;

-- ── 6. bank link ────────────────────────────────────────────
ALTER TABLE bank_transactions DROP CONSTRAINT IF EXISTS fk_bank_txn_settlement;
ALTER TABLE bank_transactions ADD CONSTRAINT fk_bank_txn_settlement
    FOREIGN KEY (matched_settlement_id) REFERENCES settlements(id) ON DELETE SET NULL;

-- ── 7. permissions ──────────────────────────────────────────
INSERT INTO permissions (resource, action, description) VALUES
    ('drivers',     'read',   'View drivers'),
    ('drivers',     'write',  'Create and edit drivers'),
    ('drivers',     'delete', 'Delete drivers'),
    ('settlements', 'read',   'View driver settlements'),
    ('settlements', 'write',  'Create and edit driver settlements'),
    ('settlements', 'delete', 'Delete driver settlements')
ON CONFLICT (resource, action) DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'accounting', id FROM permissions WHERE resource IN ('drivers','settlements')
ON CONFLICT DO NOTHING;

INSERT INTO role_permissions (role, permission_id)
SELECT 'viewer', id FROM permissions WHERE resource IN ('drivers','settlements') AND action = 'read'
ON CONFLICT DO NOTHING;

COMMIT;
