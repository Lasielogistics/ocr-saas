-- Driver location pings for the dispatch live map.
-- Apply on the server:
--   docker exec -i tms-postgres psql -U tms -d tms_main < 002_driver_locations.sql
-- (place at /data/projects/tms/api/dispatch_api/migrations/002_driver_locations.sql)

CREATE TABLE IF NOT EXISTS driver_locations (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    driver_id   uuid NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    lat         double precision NOT NULL,
    lng         double precision NOT NULL,
    accuracy    double precision,
    speed       double precision,
    heading     double precision,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_driver_locations_driver_time
    ON driver_locations (driver_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_driver_locations_tenant_time
    ON driver_locations (tenant_id, recorded_at DESC);
