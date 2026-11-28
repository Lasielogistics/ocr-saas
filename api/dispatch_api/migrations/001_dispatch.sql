-- Dispatch: driver moves, ordered stops, POD/EIR documents.
BEGIN;

CREATE TABLE IF NOT EXISTS moves (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id        uuid NOT NULL REFERENCES tenants(id),
    driver_id        uuid NOT NULL REFERENCES drivers(id),
    move_date        date NOT NULL,
    move_type        text NOT NULL DEFAULT 'custom'
        CHECK (move_type IN ('pre_pull','delivery','return','chassis_return','custom')),
    container_number text,
    chassis_number   text,
    reference        text,
    customer_name    text,
    notes            text,
    status           text NOT NULL DEFAULT 'assigned'
        CHECK (status IN ('assigned','in_progress','completed','canceled')),
    sort_order       int  NOT NULL DEFAULT 0,
    created_by       uuid REFERENCES users(id),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_moves_tenant_date ON moves (tenant_id, move_date);
CREATE INDEX IF NOT EXISTS idx_moves_driver_date ON moves (driver_id, move_date);
CREATE TRIGGER moves_updated_at BEFORE UPDATE ON moves
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

CREATE TABLE IF NOT EXISTS move_stops (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         uuid NOT NULL REFERENCES tenants(id),
    move_id           uuid NOT NULL REFERENCES moves(id) ON DELETE CASCADE,
    seq               int  NOT NULL,
    stop_type         text NOT NULL CHECK (stop_type IN ('yard','port','customer','other')),
    action            text NOT NULL,
    location_name     text NOT NULL,
    address           text,
    instructions      text,
    doc_required      text NOT NULL DEFAULT 'none' CHECK (doc_required IN ('none','pod','eir')),
    status            text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','en_route','arrived','done','skipped')),
    status_updated_at timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (move_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_move_stops_move   ON move_stops (move_id, seq);
CREATE INDEX IF NOT EXISTS idx_move_stops_tenant ON move_stops (tenant_id);
CREATE TRIGGER move_stops_updated_at BEFORE UPDATE ON move_stops
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

CREATE TABLE IF NOT EXISTS move_documents (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id          uuid NOT NULL REFERENCES tenants(id),
    move_id            uuid NOT NULL REFERENCES moves(id) ON DELETE CASCADE,
    stop_id            uuid NOT NULL REFERENCES move_stops(id) ON DELETE CASCADE,
    doc_type           text NOT NULL CHECK (doc_type IN ('pod','eir','photo')),
    file_path          text NOT NULL,
    content_type       text NOT NULL DEFAULT 'image/jpeg',
    file_size          int,
    uploaded_by_driver uuid REFERENCES drivers(id),
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_move_documents_stop   ON move_documents (stop_id);
CREATE INDEX IF NOT EXISTS idx_move_documents_tenant ON move_documents (tenant_id);

INSERT INTO permissions (resource, action, description)
SELECT v.r, v.a, v.d
FROM (VALUES
    ('dispatch','read','View dispatch moves and documents'),
    ('dispatch','write','Create and edit dispatch moves'),
    ('dispatch','delete','Delete dispatch moves')
) AS v(r, a, d)
ON CONFLICT (resource, action) DO NOTHING;

COMMIT;
