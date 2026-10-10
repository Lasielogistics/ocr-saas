-- Auto-book searches that run on the server.
--
-- A search used to live in the browser tab that started it, so it died with a refresh. It is
-- now a row here that a worker inside the APM service picks up whenever next_run_at is due.
-- The page only adds, stops and displays rows, so a search keeps going with no browser open
-- and survives a restart of the service.
--
-- A search ends when it books (status 'booked'), when someone stops it ('stopped'), or when
-- it runs past expires_at or its target date ('expired'). expires_at NULL means run until an
-- appointment is booked.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 012_termpoint_autobook.sql

BEGIN;

CREATE TABLE IF NOT EXISTS termpoint_autobook_searches (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    container_num   text NOT NULL,
    -- TERMPoint appointment type code: IP, MD, MP, ...
    appt_type       text NOT NULL,
    -- 'first' (soonest slot in a 7-day scan), 'slot' (one target time), 'range' (a window).
    mode            text NOT NULL,
    -- Mode-specific settings exactly as the page sent them (dates, times, flags).
    config          jsonb NOT NULL DEFAULT '{}'::jsonb,
    retry_base      integer NOT NULL DEFAULT 60,
    use_exp_backoff boolean NOT NULL DEFAULT false,
    status          text NOT NULL DEFAULT 'searching',
    -- How long the user asked it to run: 'until_booked', 'day' or 'hours'. Display only;
    -- expires_at is what the worker enforces.
    run_until       text NOT NULL DEFAULT 'until_booked',
    expires_at      timestamptz,
    attempt_count   integer NOT NULL DEFAULT 0,
    next_run_at     timestamptz NOT NULL DEFAULT now(),
    last_run_at     timestamptz,
    appointment_id  text,
    booked_date     date,
    booked_time     time,
    -- Most recent entries only: [{ts, msg, type}, ...]
    logs            jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE termpoint_autobook_searches DROP CONSTRAINT IF EXISTS termpoint_autobook_searches_status_check;
ALTER TABLE termpoint_autobook_searches ADD CONSTRAINT termpoint_autobook_searches_status_check
  CHECK (status IN ('searching', 'booked', 'stopped', 'expired', 'failed'));

ALTER TABLE termpoint_autobook_searches DROP CONSTRAINT IF EXISTS termpoint_autobook_searches_mode_check;
ALTER TABLE termpoint_autobook_searches ADD CONSTRAINT termpoint_autobook_searches_mode_check
  CHECK (mode IN ('first', 'slot', 'range'));

-- The worker polls for searches that are due.
CREATE INDEX IF NOT EXISTS idx_termpoint_autobook_due
  ON termpoint_autobook_searches (next_run_at) WHERE status = 'searching';

CREATE INDEX IF NOT EXISTS idx_termpoint_autobook_tenant
  ON termpoint_autobook_searches (tenant_id, created_at DESC);

DROP TRIGGER IF EXISTS termpoint_autobook_searches_updated_at ON termpoint_autobook_searches;
CREATE TRIGGER termpoint_autobook_searches_updated_at BEFORE UPDATE ON termpoint_autobook_searches
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();

COMMIT;
