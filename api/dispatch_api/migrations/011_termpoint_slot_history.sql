-- What the terminal offered each time we asked.
--
-- Every slot lookup against TERMPoint (a manual search or an auto-book cycle) is a sample of
-- what was bookable for one container, move type and appointment date at that moment. Kept
-- over time it shows when slots are released and how fast they go.
--
-- Auto-book asks every minute and the answer rarely changes, so a check is only a new row when
-- the answer differs from the previous one for the same container/type/date. An identical
-- answer extends last_seen_at and bumps check_count instead. A row therefore reads as "from
-- first_seen_at to last_seen_at the terminal offered exactly these slots".
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 011_termpoint_slot_history.sql

BEGIN;

CREATE TABLE IF NOT EXISTS termpoint_slot_checks (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    terminal        text,
    -- NULL when the lookup was not for a specific container.
    container_num   text,
    -- TERMPoint appointment type code: IP, MD, MP, ...
    appt_type       text NOT NULL,
    appt_date       date NOT NULL,
    -- Who asked first: 'manual' (someone searching) or 'autobook' (a pending search cycling).
    source          text NOT NULL DEFAULT 'manual',
    slot_count      integer NOT NULL DEFAULT 0,
    -- Sum of the per-slot counts, NULL when the terminal gave no counts.
    total_available integer,
    -- Fingerprint of the slots and their counts; equal hashes are the same answer.
    slots_hash      text NOT NULL,
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz NOT NULL DEFAULT now(),
    check_count     integer NOT NULL DEFAULT 1,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- The history view and the "same as last time?" lookup both read one container's checks,
-- newest first.
CREATE INDEX IF NOT EXISTS idx_termpoint_slot_checks_container
  ON termpoint_slot_checks (tenant_id, container_num, appt_type, appt_date, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_termpoint_slot_checks_date
  ON termpoint_slot_checks (tenant_id, appt_date, last_seen_at DESC);


CREATE TABLE IF NOT EXISTS termpoint_slot_availability (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    check_id         uuid NOT NULL REFERENCES termpoint_slot_checks(id) ON DELETE CASCADE,
    tenant_id        uuid NOT NULL REFERENCES tenants(id),
    slot_start       time NOT NULL,
    slot_end         time,
    -- The slot exactly as the terminal labelled it, e.g. '01:30 - 02:00 (9)'.
    slot_label       text,
    slot_schedule_id text,
    -- Appointments left in the slot, NULL when the terminal did not say.
    available_count  integer,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_termpoint_slot_availability_check
  ON termpoint_slot_availability (check_id);

-- "Which times of day tend to be open" reads across checks by slot.
CREATE INDEX IF NOT EXISTS idx_termpoint_slot_availability_slot
  ON termpoint_slot_availability (tenant_id, slot_start);

COMMIT;
