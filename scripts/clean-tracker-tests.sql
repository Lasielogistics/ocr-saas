-- Remove what the Playwright tracker tests leave behind, and nothing else: their fake carrier pages
-- carry markers (Maersk JSON "tms_test", TESU… boxes, filler phrases). Real captures never match.
--   docker exec -i tms-postgres psql -U tms -d tms_main < scripts/clean-tracker-tests.sql
BEGIN;
CREATE TEMP TABLE test_caps AS SELECT id FROM carrier_captures WHERE
     body LIKE '%"tms_test"%' OR body LIKE '%TESU1234567%' OR body LIKE '%TESU7654321%'
  OR body LIKE '%Moves and ETA. Moves and ETA.%' OR body LIKE '%Vessel voyage details and events.%'
  OR body LIKE '%Vessel / voyage / ETA details.%' OR body LIKE '%please refer to B/L data. Suggestion%'
  OR body LIKE '%HMM TEST%' OR body LIKE '%vessel and ETA details. vessel%' OR body LIKE '%Schedule detail, vessel, ETA.%'
  OR body LIKE '%Full chain, schedule detail, ATA.%';
DELETE FROM container_tracking WHERE capture_id IN (SELECT id FROM test_caps) OR container IN ('TESU1234567', 'TESU7654321');
DELETE FROM carrier_captures WHERE id IN (SELECT id FROM test_caps);
COMMIT;
