-- Container tracking (vessel / voyage / ETA) captured from the steamship lines' own tracking pages.
--
-- How data gets here: a person clicks "Track" on the Broker Sheet, the line's page opens in their
-- Chrome, and the TMS Tracker extension (browser-extension/) forwards the data that page received
-- to POST /tracking/capture. Nothing on the server calls the carriers' sites. Each capture is kept
-- raw (carrier_captures) so a reader fixed later can re-read old captures; the parsed result per
-- container is in container_tracking.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 029_container_tracking.sql

BEGIN;

CREATE TABLE IF NOT EXISTS carrier_captures (
    id           bigserial PRIMARY KEY,
    tenant_id    uuid NOT NULL REFERENCES tenants(id),
    carrier      text NOT NULL,              -- SCAC: MAEU, ONEY, EGLV ...
    container    text,                       -- as asked (page URL); the parsed result may hold more
    kind         text NOT NULL,              -- 'json' (data response) or 'page' (page html/text)
    source_url   text,
    page_url     text,
    body         text NOT NULL,
    captured_by  uuid REFERENCES users(id),
    captured_at  timestamptz NOT NULL DEFAULT now(),
    parsed_ok    boolean,
    parse_error  text
);
CREATE INDEX IF NOT EXISTS idx_carrier_captures_container ON carrier_captures (tenant_id, container, captured_at DESC);

CREATE TABLE IF NOT EXISTS container_tracking (
    tenant_id           uuid NOT NULL REFERENCES tenants(id),
    container           text NOT NULL,
    carrier             text NOT NULL,
    status              text,                -- carrier's status, e.g. IN_PROGRESS / COMPLETED
    vessel              text,
    voyage              text,
    pol                 text,                -- port/terminal of loading
    pod_terminal        text,                -- discharge terminal as the line names it
    pod_locode          text,                -- e.g. USLSATM
    terminal            text,                -- our terminal name (APM, ITS, ...) when recognised
    atd                 timestamp,           -- actual departure from POL
    eta                 timestamp,           -- current expected arrival at POD
    eta_original        timestamp,           -- first ETA the line gave
    eta_previous        timestamp,           -- ETA before the latest change (line's own field)
    ata                 timestamp,           -- actual arrival
    discharged_at       timestamp,  
    original_vessel     text,                -- set when the box was rolled to another vessel
    carrier_updated_at  timestamptz,         -- line's own "last updated"
    eta_seen_previous   timestamp,           -- ETA TMS held before this capture (our own history)
    checked_at          timestamptz NOT NULL DEFAULT now(),
    capture_id          bigint REFERENCES carrier_captures(id),
    PRIMARY KEY (tenant_id, container)
);

COMMIT;
