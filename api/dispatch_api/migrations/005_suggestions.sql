-- Suggestions / feature requests raised by dispatchers about the app or the website.
--
-- Deletes are soft on purpose: the delete button hides a row from the page but the record
-- stays, so nothing anyone took the trouble to write down is ever actually lost.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 005_suggestions.sql

BEGIN;

CREATE TABLE IF NOT EXISTS suggestions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id),
    title       text NOT NULL,
    details     text,
    area        text NOT NULL DEFAULT 'app',
    status      text NOT NULL DEFAULT 'requested',
    priority    text NOT NULL DEFAULT 'normal',
    created_by  uuid REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    -- Soft delete: set together, never cleared by the app except via restore.
    deleted_at  timestamptz,
    deleted_by  uuid REFERENCES users(id)
);

ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_status_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_status_check
  CHECK (status IN ('requested', 'need_info', 'planned', 'in_progress', 'implemented', 'declined'));

ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_area_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_area_check
  CHECK (area IN ('app', 'website', 'both', 'other'));

ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_priority_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_priority_check
  CHECK (priority IN ('low', 'normal', 'high'));

-- The page's default view is "not deleted, newest first".
CREATE INDEX IF NOT EXISTS idx_suggestions_tenant_live
  ON suggestions (tenant_id, created_at DESC) WHERE deleted_at IS NULL;

DROP TRIGGER IF EXISTS suggestions_updated_at ON suggestions;
CREATE TRIGGER suggestions_updated_at BEFORE UPDATE ON suggestions
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();

COMMIT;
