-- Tracking per shipment (container + master B/L), not per container.
--
-- The same container number shows up on several Broker Sheet rows with different MBOLs (the box
-- is reused, or a row has the wrong number). Keyed by container alone, every such row showed one
-- shipment's ETA. Now each tracked result carries the B/L it belongs to: from the line's response
-- when it says (ONE's booking no.), else the B/L that was searched; '' = a container search that
-- didn't say which shipment (the line's latest use of that box).
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 030_tracking_by_bl.sql
BEGIN;
ALTER TABLE carrier_captures ADD COLUMN IF NOT EXISTS bl text;              -- MBOL the page was opened for
ALTER TABLE carrier_captures ADD COLUMN IF NOT EXISTS search_by text;       -- 'container' | 'bl'
ALTER TABLE container_tracking ADD COLUMN IF NOT EXISTS bl text NOT NULL DEFAULT '';
ALTER TABLE container_tracking DROP CONSTRAINT IF EXISTS container_tracking_pkey;
ALTER TABLE container_tracking ADD PRIMARY KEY (tenant_id, container, bl);
CREATE INDEX IF NOT EXISTS idx_container_tracking_bl ON container_tracking (tenant_id, bl) WHERE bl <> '';
-- ONE's results so far were stored without their booking no.; re-read them (POST /tracking/reparse).
DELETE FROM container_tracking WHERE carrier = 'ONEY' AND bl = '';
COMMIT;
