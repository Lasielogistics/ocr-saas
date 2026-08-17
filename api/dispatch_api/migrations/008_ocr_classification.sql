-- Learned document classification, on the axes the operation actually thinks in.
--
-- A single flat document_type conflated two independent things: WHO issued the paper
-- (FlexiVan, APM, Total Terminals, WBCT ...) and WHAT the transaction was (in/out,
-- empty/full, container/chassis). Splitting them matters twice over:
--
--   * the issuer IS the layout, so zone templates keyed on it can never again be applied
--     to a form they were not drawn on;
--   * the transaction axes are independent, so an impossible combination cannot be typed.
--
-- Not everything scanned is a gate transaction. Purchase receipts, tax paperwork and other
-- business documents get doc_class='business_other' and are flagged for a human, who can
-- name them freely in custom_label rather than being forced into a fixed list.
--
-- document_type is kept and DERIVED from these columns. It is load-bearing:
-- trigger_create_invoice_from_eir fires on document_type IN (container_eir_in,
-- container_eir_out), and the review page, stats endpoint and CHECK constraint all use it.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 008_ocr_classification.sql

BEGIN;

ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS location text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS equipment text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS direction text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS load_state text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS doc_class text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS custom_label text;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS classification_confidence real;
ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS needs_manual_review boolean NOT NULL DEFAULT false;

-- location is deliberately unconstrained: terminals and chassis providers come and go, and
-- a reviewer meeting a new one should not need a migration to record it.
ALTER TABLE ocr_documents DROP CONSTRAINT IF EXISTS ocr_documents_equipment_check;
ALTER TABLE ocr_documents ADD CONSTRAINT ocr_documents_equipment_check
  CHECK (equipment IS NULL OR equipment IN ('container', 'chassis'));

ALTER TABLE ocr_documents DROP CONSTRAINT IF EXISTS ocr_documents_direction_check;
ALTER TABLE ocr_documents ADD CONSTRAINT ocr_documents_direction_check
  CHECK (direction IS NULL OR direction IN ('in', 'out'));

ALTER TABLE ocr_documents DROP CONSTRAINT IF EXISTS ocr_documents_load_state_check;
ALTER TABLE ocr_documents ADD CONSTRAINT ocr_documents_load_state_check
  CHECK (load_state IS NULL OR load_state IN ('empty', 'full'));

ALTER TABLE ocr_documents DROP CONSTRAINT IF EXISTS ocr_documents_doc_class_check;
ALTER TABLE ocr_documents ADD CONSTRAINT ocr_documents_doc_class_check
  CHECK (doc_class IS NULL OR doc_class IN
         ('eir', 'pod', 'invoice', 'receipt', 'scale_ticket', 'rate_confirmation',
          'load_confirmation', 'appointment', 'business_other', 'unknown'));

CREATE INDEX IF NOT EXISTS idx_ocr_documents_location ON ocr_documents (tenant_id, location);
CREATE INDEX IF NOT EXISTS idx_ocr_documents_needs_review
  ON ocr_documents (tenant_id, created_at DESC) WHERE needs_manual_review;


-- The training corpus. One row per human decision, append-only, soft-deleted rather than
-- overwritten so a classifier change can be replayed over the full history.
--
-- The document text is not copied here - it is read from ocr_documents.ocr_text via job_id.
-- Labels therefore follow the document if it is re-OCR'd.
CREATE TABLE IF NOT EXISTS ocr_classification_labels (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id),
    job_id       text NOT NULL,
    location     text,
    equipment    text,
    direction    text,
    load_state   text,
    doc_class    text,
    custom_label text,
    -- 'human' outranks 'seed' when both exist for a document. Seeds are derived from
    -- filenames and issuer markers to get the classifier off the ground; they are weak and
    -- must never silently outvote a person.
    source       text NOT NULL DEFAULT 'human',
    created_by   uuid REFERENCES users(id),
    created_at   timestamptz NOT NULL DEFAULT now(),
    deleted_at   timestamptz
);

ALTER TABLE ocr_classification_labels DROP CONSTRAINT IF EXISTS ocr_classification_labels_source_check;
ALTER TABLE ocr_classification_labels ADD CONSTRAINT ocr_classification_labels_source_check
  CHECK (source IN ('human', 'seed'));

CREATE INDEX IF NOT EXISTS idx_ocr_class_labels_train
  ON ocr_classification_labels (tenant_id, created_at DESC) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_ocr_class_labels_job
  ON ocr_classification_labels (job_id) WHERE deleted_at IS NULL;

COMMIT;
