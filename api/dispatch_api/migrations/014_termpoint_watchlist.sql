-- Containers the terminal is asked about on a schedule.
--
-- A watched container is checked by a worker inside the APM service every few minutes: is it
-- ready for an appointment, does it hold one, and what warnings has the terminal put on it.
-- last_state is the previous answer; when a new answer differs, each difference becomes a row
-- in termpoint_watch_events. An event always shows on the page (until seen_at is set) and is
-- also sent on whichever extra channels that container has switched on.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 014_termpoint_watchlist.sql

BEGIN;

CREATE TABLE IF NOT EXISTS termpoint_watchlist (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    container_num   text NOT NULL,
    note            text,
    -- Typed in by the dispatcher. The terminal does not give a last free day through the
    -- appointment API, and not every container is on the dispatch list.
    lfd             date,
    -- Extra channels on top of the page. 'app' is the LASIE Dispatch Android app.
    notify_email    boolean NOT NULL DEFAULT false,
    notify_sms      boolean NOT NULL DEFAULT false,
    notify_app      boolean NOT NULL DEFAULT false,
    -- What the terminal said last time: {ready, reasons, appointment, warnings}
    last_state      jsonb,
    last_checked_at timestamptz,
    last_changed_at timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_termpoint_watchlist_container
  ON termpoint_watchlist (tenant_id, container_num);

DROP TRIGGER IF EXISTS termpoint_watchlist_updated_at ON termpoint_watchlist;
CREATE TRIGGER termpoint_watchlist_updated_at BEFORE UPDATE ON termpoint_watchlist
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();


CREATE TABLE IF NOT EXISTS termpoint_watch_events (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    -- Kept when the container is taken off the watchlist, so the history stays readable.
    watch_id      uuid REFERENCES termpoint_watchlist(id) ON DELETE SET NULL,
    container_num text NOT NULL,
    -- 'ready', 'not_ready', 'appt_new', 'appt_gone', 'appt_status', 'appt_moved',
    -- 'warning_new', 'warning_cleared', 'lfd_soon'
    kind          text NOT NULL,
    -- 'good', 'info' or 'attention'; drives the colour on the page.
    level         text NOT NULL DEFAULT 'info',
    message       text NOT NULL,
    -- What each extra channel did: {"email": "sent"} / {"sms": "not set up"}
    delivery      jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- NULL until someone dismisses it on the page.
    seen_at       timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_termpoint_watch_events_recent
  ON termpoint_watch_events (tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_termpoint_watch_events_unseen
  ON termpoint_watch_events (tenant_id, created_at DESC) WHERE seen_at IS NULL;


-- Where the extra channels deliver to, one row per tenant.
CREATE TABLE IF NOT EXISTS termpoint_notify_settings (
    tenant_id  uuid PRIMARY KEY REFERENCES tenants(id),
    email_to   text,
    sms_to     text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
