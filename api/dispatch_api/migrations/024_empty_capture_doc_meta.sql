-- When the terminal itself made the posted document (APM's PDF metadata: created/modified,
-- author, producing program). Extra proof of when a schedule was posted, independent of
-- when we captured it.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 024_empty_capture_doc_meta.sql
ALTER TABLE empty_captures ADD COLUMN IF NOT EXISTS document_meta jsonb;
