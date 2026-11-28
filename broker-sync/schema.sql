-- broker_sheets database schema (raw one-way mirror of the broker's Google Sheet).
-- Create the DB once:  docker exec -i tms-postgres psql -U tms -d postgres -c 'CREATE DATABASE broker_sheets OWNER tms;'
-- Then apply this:      docker exec -i tms-postgres psql -U tms -d broker_sheets < schema.sql

CREATE TABLE IF NOT EXISTS sheet_tabs (
    gid          int PRIMARY KEY,        -- worksheet id (gid)
    title        text NOT NULL,          -- tab name
    sheet_index  int,                    -- tab order in the sheet
    headers      jsonb NOT NULL,         -- ordered, uniquified column names
    row_count    int,
    last_success timestamptz,
    last_error   text,
    last_attempt timestamptz,
    synced_at    timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sheet_rows (
    id        bigserial PRIMARY KEY,
    gid       int NOT NULL REFERENCES sheet_tabs(gid) ON DELETE CASCADE,
    row_index int NOT NULL,              -- 1-based order among data rows
    data      jsonb NOT NULL             -- {header: value} for all columns
);

CREATE INDEX IF NOT EXISTS idx_sheet_rows_gid_row ON sheet_rows (gid, row_index);

-- "Sync now" from ui/broker.html. A cron job every minute (sync.py --requests) runs the
-- sync only when a request is waiting; every sync run marks waiting requests done.
CREATE TABLE IF NOT EXISTS sync_requests (
    id           bigserial PRIMARY KEY,
    requested_at timestamptz NOT NULL DEFAULT now(),
    requested_by text,
    started_at   timestamptz,
    done_at      timestamptz,
    ok           boolean,
    message      text
);
