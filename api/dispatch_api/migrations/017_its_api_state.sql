-- What the ITS service has to remember between restarts to stay inside ITS's API limits.
--
-- ITS allows one login per 30 seconds, 10 calls per 10 seconds, and answers 429 to a request
-- that repeats one sent in the last 10 minutes. More than 100 of those 429s in 24 hours and
-- ITS may end API access. So the token is kept here and reused for its 30 days, every request
-- sent is remembered by its hash together with the answer, and 429s are counted per day; the
-- client in api/its/client.py stops calling for the day well short of ITS's limit.
--
-- Every table has a mock flag. Until ITS approves API access the service runs against mocked
-- responses, and nothing recorded then may be mistaken for what ITS really said.
--
-- Apply:  docker exec -i tms-postgres psql -U tms -d tms_main < 017_its_api_state.sql

BEGIN;

CREATE TABLE IF NOT EXISTS its_api_tokens (
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    mock          boolean NOT NULL DEFAULT false,
    access_token  text,
    expires_at    timestamptz,
    obtained_at   timestamptz,
    -- The last login attempt, successful or not; the next one waits 30 seconds from this.
    last_login_at timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, mock)
);


CREATE TABLE IF NOT EXISTS its_api_requests (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id),
    -- sha256 of method, path, query and body: equal hashes are the same request to ITS.
    request_hash text NOT NULL,
    method       text NOT NULL,
    path         text NOT NULL,
    -- HTTP status of the answer; 0 when the connection failed after sending.
    status       integer NOT NULL,
    -- The answer, handed back to anyone asking the same thing within ten minutes.
    response     jsonb,
    sent_at      timestamptz NOT NULL DEFAULT now(),
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_its_api_requests_hash
  ON its_api_requests (tenant_id, request_hash);

CREATE INDEX IF NOT EXISTS idx_its_api_requests_sent
  ON its_api_requests (sent_at);


-- One row per terminal-local day.
CREATE TABLE IF NOT EXISTS its_api_usage (
    tenant_id    uuid NOT NULL REFERENCES tenants(id),
    day          date NOT NULL,
    mock         boolean NOT NULL DEFAULT false,
    calls        integer NOT NULL DEFAULT 0,
    -- 429 replies received. The client stops all calls for the day at 20.
    rate_limited integer NOT NULL DEFAULT 0,
    last_429_at  timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, day, mock)
);

COMMIT;
