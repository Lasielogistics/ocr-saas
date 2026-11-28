-- Terminal / portal logins (page: ui/terminal_logins.html, API: api/terminal_logins_api).
--
-- One row per website per tenant (eModal, Pier Trucker, Fenix, ETSLink, Ports America, ...).
-- The password is stored encrypted (Fernet, key TERMINAL_LOGINS_KEY in docker/.env) and is
-- never sent back to the browser: the page only shows that one is saved.
--
-- Used by the tms-empties service to sign in and capture schedules that sit behind a
-- login. "Test sign-in" on the page sets test_requested_at; the service signs in and writes
-- last_used_at / last_ok / last_message.
--
-- Removing a login deletes the row (keeping an old encrypted password around has no use);
-- the audit log records who saved or removed what, never the password.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 025_terminal_logins.sql

BEGIN;

CREATE TABLE IF NOT EXISTS terminal_logins (
    id                 bigserial PRIMARY KEY,
    tenant_id          uuid NOT NULL REFERENCES tenants(id),
    site               text NOT NULL,          -- key from the catalog in terminal_logins.py, or 'other-<slug>'
    label              text,                   -- display name (for 'other' sites)
    login_url          text,                   -- for 'other' sites
    username           text NOT NULL,
    password_enc       text NOT NULL,
    notes              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    updated_by         uuid REFERENCES users(id),
    test_requested_at  timestamptz,
    last_used_at       timestamptz,
    last_ok            boolean,
    last_message       text,
    UNIQUE (tenant_id, site)
);

COMMIT;
