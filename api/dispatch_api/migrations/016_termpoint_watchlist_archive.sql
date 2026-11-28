-- A scheduled container leaves the watchlist but its row is kept, set aside.
--
-- The last free day typed in for a container is still needed after it has an appointment (it is
-- what flags an appointment booked too late), so the row is archived instead of deleted. Archived
-- rows are not checked and not listed; adding the container again brings the row back.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 016_termpoint_watchlist_archive.sql

BEGIN;

ALTER TABLE termpoint_watchlist ADD COLUMN IF NOT EXISTS archived_at timestamptz;

COMMIT;
