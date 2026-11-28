-- EIR (equipment interchange receipt) capture: the tms-eir service looks up each container's
-- gate tickets on the terminal's public EIR inquiry site (APM: eirinquiry.apmterminals.com)
-- and saves the values plus a PDF (searchable text) and PNG of the ticket. Used as proof of
-- out-gate / in-gate times and attached to customer invoices.
--
-- Containers come from anywhere (broker sheet, dispatch moves, manual): every source just
-- adds rows to eir_requests; the service works the queue.
--
-- APM's site shows ONE ticket per search, for a ±3-day window around the date given, and a
-- blank page when the window holds none OR more than one. So a request says which kind of
-- event it is after, and the service picks search dates whose window can only hold that one:
--   out (first move, e.g. load out on D) -> D-3 (window D-6..D), then D-2
--   in  (last move, e.g. empty in on D)  -> D+3 (window D..D+6), then D+2
--   day (everything on day D, used for today's sweep) -> D+3
--   around (manual)                      -> D, D-3, D+3
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 026_eir.sql

BEGIN;

CREATE TABLE IF NOT EXISTS eir_tickets (
    id            bigserial PRIMARY KEY,
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    terminal      text NOT NULL,              -- 'APM'
    location      text NOT NULL,              -- the site's terminal code, e.g. 'LSA' (APM Los Angeles)
    ticket_no     text NOT NULL,
    move_raw      text,                       -- as printed: 'LOAD OUT', 'EMPTY IN', ...
    move          text,                       -- load_out | empty_in | load_in | empty_out | other
    container     text,
    size          text, type text, height text,
    chassis       text, chassis_size_type text,
    line_code     text, line_name text,       -- 'EGL', 'Evergreen Line'
    trucker_code  text, trucker_name text,    -- 'LLOV', 'LAND AIR SEA ...'
    arrived_at    timestamp,                  -- terminal local time (America/Los_Angeles)
    departed_at   timestamp,
    vessel        text, voyage text, vessel_call text, port text, release_no text,
    genset        text, driver_id text, driver_name text, temp text, scale_wt text, seals text,
    fields        jsonb,                      -- every labelled value on the ticket, as shown
    pdf_path      text, png_path text, html_path text,   -- relative to DISPATCH_DOCS_DIR
    searched_date date,                       -- the date the search used
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (terminal, location, ticket_no)
);
CREATE INDEX IF NOT EXISTS idx_eir_tickets_container ON eir_tickets (container, arrived_at);

CREATE TABLE IF NOT EXISTS eir_requests (
    id            bigserial PRIMARY KEY,
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    terminal      text NOT NULL DEFAULT 'APM',
    container     text NOT NULL,
    kind          text NOT NULL,              -- out | in | day | around
    event_date    date NOT NULL,
    source        text NOT NULL,              -- broker | dispatch | sweep | manual
    source_note   text,
    requested_by  uuid REFERENCES users(id),
    status        text NOT NULL DEFAULT 'pending',   -- pending | found | none | error
    attempts      int NOT NULL DEFAULT 0,
    next_try_at   timestamptz NOT NULL DEFAULT now(),
    last_error    text,
    ticket_ids    bigint[],
    created_at    timestamptz NOT NULL DEFAULT now(),
    done_at       timestamptz,
    UNIQUE (tenant_id, terminal, container, kind, event_date)
);
CREATE INDEX IF NOT EXISTS idx_eir_requests_due ON eir_requests (status, next_try_at);

-- One row per search sent to a terminal site (what was asked, what came back).
CREATE TABLE IF NOT EXISTS eir_searches (
    id            bigserial PRIMARY KEY,
    request_id    bigint REFERENCES eir_requests(id) ON DELETE SET NULL,
    terminal      text NOT NULL, location text NOT NULL,
    container     text NOT NULL,
    search_date   date NOT NULL,
    result        text NOT NULL,              -- ticket | blank | error
    ticket_id     bigint REFERENCES eir_tickets(id),
    error         text,
    duration_ms   int,
    searched_at   timestamptz NOT NULL DEFAULT now()
);

COMMIT;
