-- Screenshots attached to suggestions.
--
-- Own table rather than move_documents: that table's CHECK wants a stop or a container,
-- and its file endpoint sits behind dispatch permissions, while suggestions are open to
-- any signed-in user. Files live under DISPATCH_DOCS_DIR/{tenant}/suggestions/{id}/.
-- Removal is soft, like suggestions themselves: the file and row stay.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 022_suggestion_attachments.sql

BEGIN;

CREATE TABLE IF NOT EXISTS suggestion_attachments (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    suggestion_id  uuid NOT NULL REFERENCES suggestions(id),
    file_path      text NOT NULL,
    content_type   text NOT NULL,
    file_size      integer NOT NULL,
    original_name  text,
    uploaded_by    uuid REFERENCES users(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    deleted_at     timestamptz,
    deleted_by     uuid REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_suggestion_attachments_live
  ON suggestion_attachments (suggestion_id, created_at) WHERE deleted_at IS NULL;

COMMIT;
