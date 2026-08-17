-- Where each value was actually found on the page.
--
-- The extractor ran regex over the flattened OCR text, which finds a value but throws away
-- where it was. Reading the positioned words instead - tesseract reports a box per word -
-- means detecting a value and knowing its location are the same operation.
--
-- These are proposals, not answers. A scan places a box per field per document; agreement
-- across many documents of the same layout is what promotes one into a zone template, and a
-- human confirming a document is what makes it a source of truth. Nothing here is written to
-- ocr_extracted_fields.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 009_auto_boxes.sql

BEGIN;

CREATE TABLE IF NOT EXISTS ocr_auto_boxes (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    job_id        text NOT NULL,
    field_name    text NOT NULL,
    value         text,
    -- Normalized fractions of the page, the same units zone templates use, so a proposal can
    -- be promoted into a template without any conversion.
    x             double precision NOT NULL,
    y             double precision NOT NULL,
    w             double precision NOT NULL,
    h             double precision NOT NULL,
    page_number   integer NOT NULL DEFAULT 1,
    confidence    real,
    -- How it was found: 'pattern' (the value has a recognisable shape), 'label' (read from
    -- beside a printed caption), 'issuer' (a known terminal or chassis provider name).
    method        text,
    -- What the classifier called this document, recorded at scan time so a later clustering
    -- pass can group boxes by layout without re-running the classifier.
    location      text,
    document_type text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE ocr_auto_boxes DROP CONSTRAINT IF EXISTS ocr_auto_boxes_rect_check;
ALTER TABLE ocr_auto_boxes ADD CONSTRAINT ocr_auto_boxes_rect_check
  CHECK (x >= 0 AND y >= 0 AND w > 0 AND h > 0 AND x + w <= 1.0001 AND y + h <= 1.0001);

-- One proposal per field per document; a rescan replaces rather than accumulates.
CREATE UNIQUE INDEX IF NOT EXISTS uq_ocr_auto_boxes_job_field
  ON ocr_auto_boxes (job_id, field_name, page_number);

-- The clustering pass reads every box for one layout and field.
CREATE INDEX IF NOT EXISTS idx_ocr_auto_boxes_cluster
  ON ocr_auto_boxes (tenant_id, location, field_name);


CREATE TABLE IF NOT EXISTS ocr_scan_runs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    kind          text NOT NULL DEFAULT 'auto_box',
    status        text NOT NULL DEFAULT 'queued',
    total         integer NOT NULL DEFAULT 0,
    processed     integer NOT NULL DEFAULT 0,
    boxes_written integer NOT NULL DEFAULT 0,
    errors        integer NOT NULL DEFAULT 0,
    -- Resume cursor. A run killed by a restart picks up after this document rather than
    -- starting the corpus again.
    last_job_id   text,
    options       jsonb NOT NULL DEFAULT '{}'::jsonb,
    error         text,
    started_at    timestamptz,
    finished_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE ocr_scan_runs DROP CONSTRAINT IF EXISTS ocr_scan_runs_status_check;
ALTER TABLE ocr_scan_runs ADD CONSTRAINT ocr_scan_runs_status_check
  CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled'));

CREATE INDEX IF NOT EXISTS idx_ocr_scan_runs_live
  ON ocr_scan_runs (tenant_id, created_at DESC) WHERE status IN ('queued', 'running');

DROP TRIGGER IF EXISTS ocr_scan_runs_updated_at ON ocr_scan_runs;
CREATE TRIGGER ocr_scan_runs_updated_at BEFORE UPDATE ON ocr_scan_runs
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();


-- "Source of truth" is a human saying so, which is stronger than status='verified' - that
-- also gets set by other flows and fires the EIR invoice trigger.
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS completed_at timestamptz;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS completed_by uuid REFERENCES users(id);

CREATE INDEX IF NOT EXISTS idx_ocr_documents_completed
  ON ocr_documents (tenant_id, completed_at DESC) WHERE completed_at IS NOT NULL;

COMMIT;
