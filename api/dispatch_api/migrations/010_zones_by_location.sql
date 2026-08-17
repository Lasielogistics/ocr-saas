-- Key zone templates on the issuer, not the document type.
--
-- document_type was the wrong thing to hang a rectangle off. It describes the transaction -
-- container_eir_in - while a rectangle describes a piece of paper, and one transaction type
-- arrives on several different forms. A template drawn on a FlexiVan EIR was therefore being
-- applied to Total Terminals and yard paperwork that happened to share the type, which is how
-- 291 junk fields reached the review queue.
--
-- The issuer IS the layout. Keyed on it, a template can only ever be applied to the form it
-- was drawn on. The corpus scan bears this out: grouped by issuer, boxes for the same field
-- agree to within 0.3-2.4% of the page across up to 169 documents.
--
-- document_type stays on the row as history and as a fallback for templates made before this,
-- but it is no longer what a template is looked up by.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 010_zones_by_location.sql

BEGIN;

ALTER TABLE ocr_zone_templates ADD COLUMN IF NOT EXISTS location text;
ALTER TABLE ocr_zone_samples   ADD COLUMN IF NOT EXISTS location text;

-- How the template was arrived at: drawn by a person, or derived from agreement across the
-- corpus scan. A drawn one outranks a derived one for the same field.
ALTER TABLE ocr_zone_templates ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'drawn';
ALTER TABLE ocr_zone_templates DROP CONSTRAINT IF EXISTS ocr_zone_templates_origin_check;
ALTER TABLE ocr_zone_templates ADD CONSTRAINT ocr_zone_templates_origin_check
  CHECK (origin IN ('drawn', 'derived'));

-- Existing templates came from FlexiVan chassis EIRs; carry their issuer across from the
-- documents their samples were drawn on rather than guessing.
UPDATE ocr_zone_templates t
   SET location = sub.location
  FROM (SELECT s.document_type, s.field_name, mode() WITHIN GROUP (ORDER BY d.location) AS location
          FROM ocr_zone_samples s
          JOIN ocr_documents d ON d.job_id = s.job_id
         WHERE s.deleted_at IS NULL AND d.location IS NOT NULL
         GROUP BY 1, 2) sub
 WHERE t.location IS NULL
   AND t.document_type = sub.document_type
   AND t.field_name = sub.field_name;

UPDATE ocr_zone_samples s
   SET location = d.location
  FROM ocr_documents d
 WHERE s.job_id = d.job_id AND s.location IS NULL AND d.location IS NOT NULL;

-- A template with no issuer cannot be looked up any more and would sit there unused.
DELETE FROM ocr_zone_templates WHERE location IS NULL;

-- document_type is no longer the key, so it must be allowed to be absent - on samples as
-- well as templates, since a sample is recorded against the issuer now.
ALTER TABLE ocr_zone_templates ALTER COLUMN document_type DROP NOT NULL;
ALTER TABLE ocr_zone_samples   ALTER COLUMN document_type DROP NOT NULL;

DROP INDEX IF EXISTS uq_ocr_zone_templates_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ocr_zone_templates_location
  ON ocr_zone_templates (tenant_id, location, field_name, page_number);

CREATE INDEX IF NOT EXISTS idx_ocr_zone_samples_location
  ON ocr_zone_samples (tenant_id, location, field_name, page_number, created_at DESC)
  WHERE deleted_at IS NULL;

COMMIT;
