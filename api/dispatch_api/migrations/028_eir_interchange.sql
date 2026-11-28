-- APM's EIR site answers a search with a pick list when the +-3 day window holds more than one
-- ticket (interchange no., activity time, trucking company, move; each row opens the ticket).
-- The interchange no. is the list's key and differs from the ticket no. printed on the ticket.
-- (Migration 026 assumed a blank page in that case; that was wrong.)
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 028_eir_interchange.sql
ALTER TABLE eir_tickets ADD COLUMN IF NOT EXISTS interchange_no text;
CREATE INDEX IF NOT EXISTS idx_eir_tickets_interchange ON eir_tickets (interchange_no);
