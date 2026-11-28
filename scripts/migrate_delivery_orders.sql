-- ============================================================
-- Delivery Orders Migration
-- Creates: delivery_orders
--
-- Delivery orders and booking confirmations that customers send, uploaded on
-- delivery_orders.html. Unlimited OCR 2 reads each page, the local LLM maps what it read to
-- fields, and a person confirms them side by side with the document.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS delivery_orders (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID        NOT NULL REFERENCES tenants(id),
    filename        TEXT        NOT NULL,
    stored_path     TEXT        NOT NULL,
    sha256          TEXT        NOT NULL,
    page_count      INTEGER,
    status          TEXT        NOT NULL DEFAULT 'queued'
                            CHECK (status IN ('queued','processing','review','confirmed','failed')),
    progress        TEXT,                          -- e.g. 'Reading page 2 of 3'
    error_message   TEXT,
    -- [{page, engine, text, raw}] per page: engine is unlimited_ocr2, or rapidocr when the
    -- page was a photo Unlimited OCR 2 would not read inside.
    pages           JSONB,
    -- What was read, kept as it came out, so the review can show what a person changed.
    extracted       JSONB,
    -- The current values: the extraction until someone edits them.
    fields          JSONB,
    read_seconds    NUMERIC,
    extract_seconds NUMERIC,
    confirmed_at    TIMESTAMPTZ,
    confirmed_by    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_delivery_orders_tenant ON delivery_orders (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_delivery_orders_sha ON delivery_orders (tenant_id, sha256);

DROP TRIGGER IF EXISTS delivery_orders_updated_at ON delivery_orders;
CREATE TRIGGER delivery_orders_updated_at BEFORE UPDATE ON delivery_orders
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

COMMIT;
