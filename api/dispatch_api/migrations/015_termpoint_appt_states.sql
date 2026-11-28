-- The last known state of every appointment the terminal lists for us.
--
-- The watchlist stops following a container once it is scheduled, so this picks up from
-- there: each check compares what the terminal says about an appointment with the row here,
-- and a difference (status, slot, a new or cleared warning, or the appointment vanishing
-- before its time) becomes a termpoint_watch_events row with no watch_id.
--
-- A change the TMS made itself deletes the row first, so the next check takes the new state as
-- the baseline instead of reporting the dispatcher's own action back to them.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 015_termpoint_appt_states.sql

BEGIN;

CREATE TABLE IF NOT EXISTS termpoint_appt_states (
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    gate_appt_id  bigint NOT NULL,
    container_num text,
    -- {date, slot, status, statusDesc, type, warnings}
    state         jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, gate_appt_id)
);

COMMIT;
