-- Driver can pause a load, and can ask dispatch for help from a move.
--
-- Pause is a TIMESTAMP, not a move status. moves.status is a state machine that
-- update_stop_status() drives automatically (assigned -> in_progress -> completed); adding
-- a 'paused' value there would fight it — a paused move whose driver ticks off a stop would
-- get stuck, because that code only promotes from 'assigned'. Keeping pause orthogonal
-- means "paused" and "in progress" are independent facts, which is what they actually are.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 006_pause_and_help.sql

BEGIN;

ALTER TABLE moves ADD COLUMN IF NOT EXISTS paused_at    timestamptz;
ALTER TABLE moves ADD COLUMN IF NOT EXISTS pause_reason text;

CREATE TABLE IF NOT EXISTS help_requests (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    driver_id       uuid NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    -- Keep the request if the move is later deleted; the message still matters.
    move_id         uuid REFERENCES moves(id) ON DELETE SET NULL,
    message         text NOT NULL,
    status          text NOT NULL DEFAULT 'open',
    -- Where the driver was WHEN THEY ASKED. Their live position moves on; this doesn't.
    lat             double precision,
    lng             double precision,
    accuracy        double precision,
    created_at      timestamptz NOT NULL DEFAULT now(),
    acknowledged_at timestamptz,
    acknowledged_by uuid REFERENCES users(id),
    resolved_at     timestamptz,
    resolved_by     uuid REFERENCES users(id)
);

ALTER TABLE help_requests DROP CONSTRAINT IF EXISTS help_requests_status_check;
ALTER TABLE help_requests ADD CONSTRAINT help_requests_status_check
  CHECK (status IN ('open', 'acknowledged', 'resolved'));

-- The dispatch page polls for anything not yet resolved.
CREATE INDEX IF NOT EXISTS idx_help_requests_live
  ON help_requests (tenant_id, created_at DESC) WHERE status <> 'resolved';

COMMIT;
