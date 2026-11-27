-- Empty-receiving / gate schedule captures (BlueCargo-style evidence for per diem disputes).
--
-- The tms-empties service (empties/capture.py) visits each terminal's public schedule page
-- on a timer, saves a screenshot (plus the posted PDF for APM) and the page text, and
-- parses it into rows: {date, shift, line, size, status, raw}.
--
-- One row per *version* of a page: while the posted schedule doesn't change, later checks
-- only move last_seen_at and seen_count, so a row proves "this was posted from captured_at
-- until at least last_seen_at". A new screenshot is taken when the content changes and on
-- the first check of each day.
--
-- Not tenant-scoped: these are public terminal postings, the same for every tenant.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 023_empty_receiving.sql

BEGIN;

CREATE TABLE IF NOT EXISTS empty_captures (
    id             bigserial PRIMARY KEY,
    source         text NOT NULL,            -- e.g. 'its_empty', 'yti_gate' (see capture.py SOURCES)
    captured_at    timestamptz NOT NULL DEFAULT now(),
    last_seen_at   timestamptz NOT NULL DEFAULT now(),
    seen_count     integer NOT NULL DEFAULT 1,
    ok             boolean NOT NULL,
    error          text,
    trigger        text NOT NULL DEFAULT 'schedule',   -- 'schedule' | 'manual'
    page_url       text NOT NULL,
    document_url   text,                     -- APM: the daily PDF the page links to
    content_hash   text,
    page_text      text,
    parsed         jsonb,                    -- [{date, shift, line, line_raw, size, size_raw, status, raw}]
    parse_note     text,                     -- why parsing found nothing, if it didn't
    screenshot_path text,                    -- relative to the captures root
    document_path  text,
    image_path     text,                     -- PDF page rendered to an image
    duration_ms    integer
);

CREATE INDEX IF NOT EXISTS idx_empty_captures_source_time ON empty_captures (source, captured_at DESC);

-- "Capture now" from the page; the service polls this.
CREATE TABLE IF NOT EXISTS empty_capture_requests (
    id            bigserial PRIMARY KEY,
    requested_at  timestamptz NOT NULL DEFAULT now(),
    requested_by  uuid REFERENCES users(id),
    started_at    timestamptz,
    done_at       timestamptz
);

COMMIT;
