-- Bulk OCR re-runs started from the review page's Pipeline panel.
--
-- One row per run: which OCR type, which slice of the corpus, and how far it has got. The
-- worker walks the matching documents in job_id order and checkpoints last_job_id, so a run
-- survives a worker restart and is cancellable between documents - the same shape as
-- ocr_zone_backfill_runs.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 020_ocr_reprocess_runs.sql

BEGIN;

CREATE TABLE IF NOT EXISTS ocr_reprocess_runs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    -- tesseract / rapidocr / vision re-read the page; reclassify reuses the stored text.
    ocr_type      text NOT NULL,
    -- stuck_failed / needs_review / unreviewed. Human-verified documents are never in scope.
    scope         text NOT NULL,
    status        text NOT NULL DEFAULT 'queued',
    total         integer NOT NULL DEFAULT 0,
    processed     integer NOT NULL DEFAULT 0,
    changed       integer NOT NULL DEFAULT 0,
    errors        integer NOT NULL DEFAULT 0,
    last_job_id   text,
    options       jsonb NOT NULL DEFAULT '{}'::jsonb,
    error         text,
    started_at    timestamptz,
    finished_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ocr_reprocess_runs_status_check
        CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_ocr_reprocess_runs_recent
    ON ocr_reprocess_runs (tenant_id, created_at DESC);

DROP TRIGGER IF EXISTS ocr_reprocess_runs_updated_at ON ocr_reprocess_runs;
CREATE TRIGGER ocr_reprocess_runs_updated_at
    BEFORE UPDATE ON ocr_reprocess_runs
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

COMMIT;
