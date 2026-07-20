-- ============================================================
-- Fix: create_invoice_from_eir() must set tenant_id
-- Resolves tenant from the OCR doc, else the container,
-- else the default Land Air Sea tenant.
-- Also backfills any NULL tenant_id rows left behind.
-- ============================================================

BEGIN;

CREATE OR REPLACE FUNCTION create_invoice_from_eir()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_container_id   UUID;
    v_container_num  TEXT;
    v_shipment_type  TEXT;
    v_account_id     UUID;
    v_invoice_id     UUID;
    v_next_num       INTEGER;
    v_tenant_id      UUID;
BEGIN
    -- Only fire on status = 'verified' for EIR document types
    IF NEW.status = 'verified'
       AND NEW.document_type IN ('container_eir_in', 'container_eir_out')
       AND (OLD.status IS DISTINCT FROM NEW.status OR OLD.status IS NULL)
    THEN
        -- Resolve tenant: OCR doc → container → default Land Air Sea
        v_tenant_id := NEW.tenant_id;

        -- Resolve container
        IF NEW.container_number IS NOT NULL THEN
            SELECT id, tenant_id INTO v_container_id, v_tenant_id
            FROM containers
            WHERE container_number = NEW.container_number
            LIMIT 1;

            IF NOT FOUND THEN
                v_container_id := NULL;
            END IF;
        END IF;

        IF v_tenant_id IS NULL THEN
            v_tenant_id := COALESCE(
                NEW.tenant_id,
                '00000000-0000-0000-0000-000000000001'::uuid
            );
        END IF;

        -- If container doesn't exist, create a minimal one (with tenant)
        IF NEW.container_number IS NOT NULL AND v_container_id IS NULL THEN
            INSERT INTO containers (container_number, tenant_id)
            VALUES (NEW.container_number, v_tenant_id)
            RETURNING id INTO v_container_id;
        END IF;

        v_container_num := NEW.container_number;
        v_shipment_type := CASE NEW.document_type
            WHEN 'container_eir_in'  THEN 'import'
            WHEN 'container_eir_out' THEN 'export'
        END;

        -- Try to find a matching client_account by company name on the container
        -- Fall back to null (unassigned invoice, user assigns later)
        SELECT ca.id INTO v_account_id
        FROM client_accounts ca
        JOIN clients c ON c.id = ca.client_id
        WHERE c.name = (
            SELECT "Company" FROM containers WHERE id = v_container_id
        )
          AND ca.is_active = TRUE
          AND ca.tenant_id = v_tenant_id
        LIMIT 1;

        -- Get next invoice number
        SELECT get_next_invoice_number() INTO v_next_num;

        -- Create the draft invoice
        INSERT INTO invoices (
            invoice_number,
            invoice_number_int,
            tenant_id,
            client_account_id,
            container_id,
            shipment_type,
            status,
            issue_date,
            due_date
        ) VALUES (
            'INV-' || v_next_num,
            v_next_num,
            v_tenant_id,
            v_account_id,
            v_container_id,
            v_shipment_type,
            'draft',
            CURRENT_DATE,
            CURRENT_DATE + INTERVAL '30 days'
        )
        RETURNING id INTO v_invoice_id;

        -- Create audit event
        INSERT INTO invoice_events (invoice_id, event_type, notes)
        VALUES (
            v_invoice_id,
            'created',
            'Auto-created from EIR verification. Container: ' || COALESCE(v_container_num, 'unknown')
        );
    END IF;

    RETURN NEW;
END;
$$;

-- Backfill any rows that slipped through before this fix
UPDATE invoices        SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
UPDATE containers      SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
UPDATE clients         SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
UPDATE client_accounts SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
UPDATE rate_sheets     SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;

COMMIT;
