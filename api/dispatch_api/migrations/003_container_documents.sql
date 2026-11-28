-- Anchor dispatch documents to a container + lifecycle stage, not just a move stop.
--
-- Documents used to hang exclusively off move_stops (move_id/stop_id NOT NULL), which
-- meant a scanned EIR could only exist for a container that had been dispatched through
-- the TMS. Most containers on the dispatch board have no move at all — historical loads
-- especially — so a dispatcher had nowhere to file a scan.
--
-- After this migration a document is anchored by EITHER a stop (driver uploads, unchanged)
-- OR a container number (dispatcher scans), and both carry the lifecycle stage so the
-- container board can show the driver's copy and the dispatcher's copy side by side.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 003_container_documents.sql

BEGIN;

ALTER TABLE move_documents ALTER COLUMN move_id DROP NOT NULL;
ALTER TABLE move_documents ALTER COLUMN stop_id DROP NOT NULL;

ALTER TABLE move_documents ADD COLUMN IF NOT EXISTS container_number text;
ALTER TABLE move_documents ADD COLUMN IF NOT EXISTS stage text;
ALTER TABLE move_documents ADD COLUMN IF NOT EXISTS uploaded_by_user uuid REFERENCES users(id);

-- Lifecycle stage the document evidences.
ALTER TABLE move_documents DROP CONSTRAINT IF EXISTS move_documents_stage_check;
ALTER TABLE move_documents ADD CONSTRAINT move_documents_stage_check
  CHECK (stage IS NULL OR stage IN ('outgate', 'delivery', 'ingate', 'other'));

-- Every document must be reachable from something.
ALTER TABLE move_documents DROP CONSTRAINT IF EXISTS move_documents_anchor_check;
ALTER TABLE move_documents ADD CONSTRAINT move_documents_anchor_check
  CHECK (stop_id IS NOT NULL OR container_number IS NOT NULL);

CREATE INDEX IF NOT EXISTS idx_move_documents_container
  ON move_documents (tenant_id, container_number, stage);

-- Backfill existing driver uploads so they surface on the container board.
UPDATE move_documents d
   SET container_number = upper(trim(m.container_number))
  FROM moves m
 WHERE m.id = d.move_id
   AND d.container_number IS NULL
   AND m.container_number IS NOT NULL;

UPDATE move_documents d
   SET stage = CASE
         WHEN d.doc_type = 'pod' THEN 'delivery'
         WHEN d.doc_type = 'eir' AND m.move_type = 'pre_pull' THEN 'outgate'
         WHEN d.doc_type = 'eir' AND m.move_type = 'return'   THEN 'ingate'
         ELSE 'other'
       END
  FROM moves m
 WHERE m.id = d.move_id
   AND d.stage IS NULL;

COMMIT;
