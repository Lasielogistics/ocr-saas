-- What each auto-book run saw.
--
-- termpoint_slot_checks folds identical answers together, which is right for studying when
-- availability changes but hides the individual attempts. This keeps one row per cycle of a
-- search: when it ran, every date it asked about, the slots the terminal offered, and what
-- the run did with them.
--
-- Rows outlive the search (search_id goes NULL when a search is removed) so the history for a
-- container stays complete.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 013_termpoint_autobook_runs.sql

BEGIN;

CREATE TABLE IF NOT EXISTS termpoint_autobook_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    search_id       uuid REFERENCES termpoint_autobook_searches(id) ON DELETE SET NULL,
    container_num   text NOT NULL,
    appt_type       text NOT NULL,
    mode            text NOT NULL,
    -- Cycle number within the search.
    attempt         integer NOT NULL,
    -- 'no_slot' (nothing matched), 'booked', 'booking_failed', 'error' (lookup failed).
    outcome         text NOT NULL,
    slot_count      integer NOT NULL DEFAULT 0,
    -- Sum of the per-slot counts, NULL when the terminal gave none.
    total_available integer,
    -- The slot the run went for, whether or not the booking succeeded.
    picked_date     date,
    picked_time     time,
    -- Every date the run asked about, in order:
    -- [{"date": "2026-10-13", "slots": [{"start": "01:30", "end": "02:00", "available": 9}]}]
    results         jsonb NOT NULL DEFAULT '[]'::jsonb,
    ran_at          timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE termpoint_autobook_runs DROP CONSTRAINT IF EXISTS termpoint_autobook_runs_outcome_check;
ALTER TABLE termpoint_autobook_runs ADD CONSTRAINT termpoint_autobook_runs_outcome_check
  CHECK (outcome IN ('no_slot', 'booked', 'booking_failed', 'error'));

-- The history popup reads one container's runs, newest first.
CREATE INDEX IF NOT EXISTS idx_termpoint_autobook_runs_container
  ON termpoint_autobook_runs (tenant_id, container_num, ran_at DESC);

CREATE INDEX IF NOT EXISTS idx_termpoint_autobook_runs_search
  ON termpoint_autobook_runs (search_id, attempt);

COMMIT;
