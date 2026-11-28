-- EIR lookups triggered by the driver, not by routine checks.
--
-- When a driver marks a stop at APM as done (driver app -> move_stops.status = 'done'), this
-- queues an EIR lookup for that container and wakes the tms-eir service (NOTIFY eir). That is
-- the intended way to find EIRs: one search right after the gate move, nothing in between.
--
-- Until drivers complete every APM stop in the app, tms-eir also runs ROUTINE CHECKS (broker
-- sheet + dispatch scan every 30 min, nightly sweep). Once this trigger covers all moves, turn
-- those off with EIR_ROUTINE_CHECKS=0 on the eir service (docker-compose.yml) and delete them.
--
-- The first search waits 10 minutes so APM has time to post the ticket; tms-eir retries recent
-- dates every 3 hours if it isn't there yet.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 027_eir_stop_trigger.sql

BEGIN;

CREATE OR REPLACE FUNCTION eir_on_stop_done() RETURNS trigger AS $$
DECLARE
    cntr text;
    a    text := lower(NEW.action);
    k    text;
BEGIN
    IF NEW.location_name !~* '^\s*(APM|APMT|APM\s*TERMINALS?|PIER\s*400)\M' THEN
        RETURN NEW;
    END IF;
    SELECT upper(regexp_replace(container_number, '\s', '', 'g')) INTO cntr FROM moves WHERE id = NEW.move_id;
    IF cntr IS NULL OR cntr !~ '^[A-Z]{4}\d{6,7}$' THEN
        RETURN NEW;
    END IF;
    k := CASE WHEN a ~ '(out-?gate|pick|hook container)' THEN 'out'
              WHEN a ~ '(in-?gate|return|drop empty|drop container|drop load)' THEN 'in'
              ELSE 'day' END;   -- 'day' = whatever happened at APM today
    INSERT INTO eir_requests (tenant_id, container, kind, event_date, source, source_note, next_try_at)
    VALUES (NEW.tenant_id, cntr, k, (now() AT TIME ZONE 'America/Los_Angeles')::date, 'trigger',
            'driver completed: ' || NEW.action, now() + interval '10 minutes')
    ON CONFLICT (tenant_id, terminal, container, kind, event_date) DO NOTHING;
    PERFORM pg_notify('eir', 'stop ' || NEW.id);
    RETURN NEW;
EXCEPTION WHEN others THEN
    -- Never let an EIR problem block the driver's stop update.
    RAISE WARNING 'eir_on_stop_done: %', SQLERRM;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS move_stops_eir ON move_stops;
CREATE TRIGGER move_stops_eir
    AFTER UPDATE OF status ON move_stops
    FOR EACH ROW
    WHEN (NEW.status = 'done' AND OLD.status IS DISTINCT FROM 'done')
    EXECUTE FUNCTION eir_on_stop_done();

COMMIT;
