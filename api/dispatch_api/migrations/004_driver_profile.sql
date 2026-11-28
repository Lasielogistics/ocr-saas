-- Driver profile fields for the drivers page and the map tags.
--
-- The drivers table only had name/phone/email/pay. The dispatch map needs a short,
-- human-sayable ID and a plate ("#1 · Talha Masood · 8ABC123") — the internal UUID is
-- unusable on a label — and the drivers page shows a photo placeholder.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 004_driver_profile.sql

BEGIN;

-- Short code shown on cards and map tags. Text, not an integer: real fleets use
-- things like "D-01" or a payroll number, and this keeps that door open.
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS driver_code text;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS license_plate text;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS photo_url text;
-- When the Supabase invite was last sent, so the page can show "no login yet".
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS supabase_invited_at timestamptz;

-- Codes must be unique per tenant, but stay optional.
CREATE UNIQUE INDEX IF NOT EXISTS drivers_tenant_code_key
  ON drivers (tenant_id, driver_code) WHERE driver_code IS NOT NULL;

UPDATE drivers SET driver_code = '1'
 WHERE driver_code IS NULL AND name = 'Talha Masood';

COMMIT;
