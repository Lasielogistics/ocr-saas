-- Our trucks' gate moves at ITS, and where each truck was every time we looked.
--
-- ITS lists every gate transaction for a trucking company's SCAC on a shift date, with the
-- truck's current position (IN-GATE, IN-YARD, WINDOW, OUT-GATE, EXIT). It only ever gives the
-- current position, so the ITS service asks every 15 minutes while the gate is open and keeps
-- each position it sees in its_gate_positions. From those, a visit's turn time is the first
-- IN-GATE to EXIT.
--
-- One truck visit can carry two transactions (an empty in and a full out); they share a driver
-- license and shift date and are grouped into a visit when read, not here.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 019_its_gate.sql

BEGIN;

CREATE TABLE IF NOT EXISTS its_gate_transactions (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    -- ITS's gateTransId.
    gate_trans_id  text NOT NULL,
    shift_date     date NOT NULL,
    ticket_num     text,
    trans_at       timestamptz,
    -- BARE-IN, EMPTY-IN, FULL-IN, BARE-OUT, EMPTY-OUT, FULL-OUT
    function_dsc   text,
    -- OK, COMPLETE, TROUBLE, CANCEL
    status_dsc     text,
    container_num  text,
    chassis_num    text,
    driver_license text,
    trucking_scac  text,
    shipping_line  text,
    -- The latest position ITS reported, and when the truck reached it.
    position_dsc   text,
    position_at    timestamptz,
    -- The transaction exactly as ITS last returned it.
    raw            jsonb,
    mock           boolean NOT NULL DEFAULT false,
    first_seen_at  timestamptz NOT NULL DEFAULT now(),
    last_seen_at   timestamptz NOT NULL DEFAULT now(),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_its_gate_transactions_trans
  ON its_gate_transactions (tenant_id, mock, gate_trans_id);

CREATE INDEX IF NOT EXISTS idx_its_gate_transactions_shift
  ON its_gate_transactions (tenant_id, shift_date, trans_at);

CREATE INDEX IF NOT EXISTS idx_its_gate_transactions_container
  ON its_gate_transactions (tenant_id, container_num, trans_at DESC);

DROP TRIGGER IF EXISTS its_gate_transactions_updated_at ON its_gate_transactions;
CREATE TRIGGER its_gate_transactions_updated_at BEFORE UPDATE ON its_gate_transactions
  FOR EACH ROW EXECUTE FUNCTION update_updated_at();


CREATE TABLE IF NOT EXISTS its_gate_positions (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    transaction_id uuid NOT NULL REFERENCES its_gate_transactions(id) ON DELETE CASCADE,
    position_dsc   text NOT NULL,
    position_at    timestamptz NOT NULL,
    status_dsc     text,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- A position ITS keeps reporting is one row, not one per check.
CREATE UNIQUE INDEX IF NOT EXISTS uq_its_gate_positions_step
  ON its_gate_positions (transaction_id, position_dsc, position_at);

COMMIT;
