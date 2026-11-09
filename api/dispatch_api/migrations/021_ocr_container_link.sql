-- Link a scanned document to the container it is about.
--
-- ocr_documents.container_number has existed since the start and was never written, so no
-- scan was tied to a container. It now holds the link: set automatically when the scan
-- names exactly one container the TMS knows (by filename or a check-digit-valid extracted
-- number), or by a reviewer from the review page.
--
-- container_linked_by records which, so a reviewer's decision - including unlinking - is
-- never overridden by the next automatic pass.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 021_ocr_container_link.sql

BEGIN;

ALTER TABLE ocr_documents ADD COLUMN IF NOT EXISTS container_linked_by text;
ALTER TABLE ocr_documents DROP CONSTRAINT IF EXISTS ocr_documents_container_linked_by_check;
ALTER TABLE ocr_documents ADD CONSTRAINT ocr_documents_container_linked_by_check
  CHECK (container_linked_by IS NULL OR container_linked_by IN ('auto', 'reviewer'));

CREATE INDEX IF NOT EXISTS idx_ocr_documents_container
  ON ocr_documents (tenant_id, container_number) WHERE container_number IS NOT NULL;

COMMIT;
