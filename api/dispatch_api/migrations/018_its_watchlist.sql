-- Import containers at ITS that are asked about on a schedule.
--
-- A worker inside the ITS service asks ITS about every watched container that has not been
-- delivered, every 15 minutes: is it available, where is it, which holds are on it, when is
-- its last free day and what does it owe. last_state is the previous answer; when a new answer
-- differs, each difference that matters becomes a row in its_watch_events, shown on the page
-- and emailed when the container has email switched on.
--
-- A delivered container keeps its row (delivered_at set) and is no longer asked about.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 018_its_watchlist.sql

BEGIN;

CREATE TABLE IF NOT EXISTS its_watchlist (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    container_num   text NOT NULL,
    note            text,
    notify_email    boolean NOT NULL DEFAULT true,
    -- The container as ITS last described it (the containerAvailabilities entry).
    last_state      jsonb,
    -- True when last_state came from mocked responses, not from ITS.
    mock            boolean NOT NULL DEFAULT false,
    -- Dated alerts already raised, so a last free day is announced once: {"lfd": "2026-10-13"}
    alerted         jsonb NOT NULL DEFAULT '{}'::jsonb,
    delivered_at    timestamptz,
    last_checked_at timestamptz,
    last_changed_at timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_its_watchlist_container
  ON its_watchlist (tenant_id, container_num);

DROP TRIGGER IF EXISTS its_watchlist_updated_at ON its_watchlist;
CREATE TRIGGER its_watchlist_updated_at BEFORE UPDATE ON its_watchlist
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();


CREATE TABLE IF NOT EXISTS its_watch_events (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    -- Kept when the container is taken off the watchlist, so the history stays readable.
    watch_id      uuid REFERENCES its_watchlist(id) ON DELETE SET NULL,
    container_num text NOT NULL,
    -- 'available', 'unavailable', 'hold_added', 'hold_released', 'lfd_soon', 'dwell_lfd_soon',
    -- 'demurrage', 'spot_problem', 'delivered'
    kind          text NOT NULL,
    -- 'good', 'info' or 'attention'; drives the colour on the page.
    level         text NOT NULL DEFAULT 'info',
    message       text NOT NULL,
    -- What each extra channel did: {"email": "sent"}
    delivery      jsonb NOT NULL DEFAULT '{}'::jsonb,
    mock          boolean NOT NULL DEFAULT false,
    -- NULL until someone dismisses it on the page.
    seen_at       timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_its_watch_events_recent
  ON its_watch_events (tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_its_watch_events_container
  ON its_watch_events (tenant_id, container_num, created_at DESC);


-- Where alerts are emailed to, one row per tenant.
CREATE TABLE IF NOT EXISTS its_notify_settings (
    tenant_id  uuid PRIMARY KEY REFERENCES tenants(id),
    email_to   text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
