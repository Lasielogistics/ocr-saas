-- Zone OCR: per-document-type rectangles saying where each field lives on the page.
--
-- Coordinates are normalized fractions of the rendered page (0..1) with x/y at the top-left
-- corner, so they are independent of zoom, DPI and paper size. The browser divides mouse
-- pixels by the rendered canvas size; the server multiplies by the rasterized page size.
-- Nothing in between needs to agree on a scale.
--
-- ocr_zone_templates is a CACHE. It can always be rebuilt from ocr_zone_samples, which is the
-- append-only log of every rectangle a human actually drew. That split is deliberate: the
-- aggregation rule that turns samples into a template will be wrong the first time, and
-- recomputing from the log lets it be re-derived instead of permanently drifted.
--
-- Samples are soft-deleted so that resetting a zone cannot be undone by a later recompute.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 007_ocr_zones.sql

BEGIN;

CREATE TABLE IF NOT EXISTS ocr_zone_templates (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    document_type  text NOT NULL,
    field_name     text NOT NULL,
    page_number    integer NOT NULL DEFAULT 1,
    -- Normalized 0..1 fractions of the page. x,y is the top-left corner.
    x              double precision NOT NULL,
    y              double precision NOT NULL,
    w              double precision NOT NULL,
    h              double precision NOT NULL,
    -- Reference geometry in PDF points, for diagnosing a type whose pages are not all the
    -- same paper size. Recorded only; never used in the coordinate math.
    page_width_pt  double precision,
    page_height_pt double precision,
    sample_count   integer NOT NULL DEFAULT 0,
    created_by     uuid REFERENCES users(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- 1.0001 rather than 1.0: the aggregation clamps in float, and an exact-edge box would
-- otherwise fail the constraint on a rounding error.
ALTER TABLE ocr_zone_templates DROP CONSTRAINT IF EXISTS ocr_zone_templates_rect_check;
ALTER TABLE ocr_zone_templates ADD CONSTRAINT ocr_zone_templates_rect_check
  CHECK (x >= 0 AND y >= 0 AND w > 0 AND h > 0 AND x + w <= 1.0001 AND y + h <= 1.0001);

-- No CHECK on document_type on purpose: the review UI's "+ New Type" mints arbitrary
-- snake_case names, and a zone for a type the app invented is still a valid zone.
CREATE UNIQUE INDEX IF NOT EXISTS uq_ocr_zone_templates_key
  ON ocr_zone_templates (tenant_id, document_type, field_name, page_number);


CREATE TABLE IF NOT EXISTS ocr_zone_samples (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    document_type  text NOT NULL,
    field_name     text NOT NULL,
    page_number    integer NOT NULL DEFAULT 1,
    -- Soft link, no FK: documents get purged, the training signal should outlive them.
    job_id         text,
    x              double precision NOT NULL,
    y              double precision NOT NULL,
    w              double precision NOT NULL,
    h              double precision NOT NULL,
    ocr_text       text,   -- what the engine read from this exact rectangle
    final_value    text,   -- what the human kept; backfilled when the document is saved
    engine         text,   -- 'tesseract' | 'tesseract_low' | 'vision_llm' | 'none'
    confidence     real,
    source         text NOT NULL DEFAULT 'user_draw',
    created_by     uuid REFERENCES users(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    deleted_at     timestamptz
);

-- Only human-drawn rectangles are training signal. Rows produced by applying an existing
-- template must never be written here, or the aggregation starts averaging its own output
-- and the template can never move again.
ALTER TABLE ocr_zone_samples DROP CONSTRAINT IF EXISTS ocr_zone_samples_source_check;
ALTER TABLE ocr_zone_samples ADD CONSTRAINT ocr_zone_samples_source_check
  CHECK (source IN ('user_draw', 'import'));

ALTER TABLE ocr_zone_samples DROP CONSTRAINT IF EXISTS ocr_zone_samples_rect_check;
ALTER TABLE ocr_zone_samples ADD CONSTRAINT ocr_zone_samples_rect_check
  CHECK (x >= 0 AND y >= 0 AND w > 0 AND h > 0 AND x + w <= 1.0001 AND y + h <= 1.0001);

-- The aggregation reads the newest N live samples for exactly one field.
CREATE INDEX IF NOT EXISTS idx_ocr_zone_samples_key
  ON ocr_zone_samples (tenant_id, document_type, field_name, page_number, created_at DESC)
  WHERE deleted_at IS NULL;

-- The review modal asks "which boxes were drawn on this document?"
CREATE INDEX IF NOT EXISTS idx_ocr_zone_samples_job
  ON ocr_zone_samples (job_id) WHERE deleted_at IS NULL;


CREATE TABLE IF NOT EXISTS ocr_zone_backfill_runs (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    document_type  text NOT NULL,
    status         text NOT NULL DEFAULT 'queued',
    total          integer NOT NULL DEFAULT 0,
    processed      integer NOT NULL DEFAULT 0,
    fields_written integer NOT NULL DEFAULT 0,
    -- Resume cursor: a run that dies partway through restarts after this job.
    last_job_id    text,
    options        jsonb NOT NULL DEFAULT '{}'::jsonb,
    error          text,
    started_at     timestamptz,
    finished_at    timestamptz,
    created_by     uuid REFERENCES users(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE ocr_zone_backfill_runs DROP CONSTRAINT IF EXISTS ocr_zone_backfill_runs_status_check;
ALTER TABLE ocr_zone_backfill_runs ADD CONSTRAINT ocr_zone_backfill_runs_status_check
  CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled'));

-- The UI polls for "is anything running right now?"
CREATE INDEX IF NOT EXISTS idx_ocr_zone_backfill_live
  ON ocr_zone_backfill_runs (tenant_id, created_at DESC)
  WHERE status IN ('queued', 'running');


DROP TRIGGER IF EXISTS ocr_zone_templates_updated_at ON ocr_zone_templates;
CREATE TRIGGER ocr_zone_templates_updated_at BEFORE UPDATE ON ocr_zone_templates
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();

DROP TRIGGER IF EXISTS ocr_zone_backfill_runs_updated_at ON ocr_zone_backfill_runs;
CREATE TRIGGER ocr_zone_backfill_runs_updated_at BEFORE UPDATE ON ocr_zone_backfill_runs
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();

COMMIT;
