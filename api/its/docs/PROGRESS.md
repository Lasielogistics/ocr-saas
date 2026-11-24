# ITS API Progress

## Status: built and running on mocked data; waiting on ITS API approval email ("Enable Your Access to ITS APIs")

API Terms of Use were submitted from the TMS 2.0 account. Nothing calls the live API until ITS
approves by email, the link in that email is clicked, and the service is switched to live (below).

## Going live after ITS approves

1. Click the link in the "Enable Your Access to ITS APIs" email.
2. On the server, edit `/data/projects/tms/docker/.env`: fill `ITS_USERNAME`, `ITS_PASSWORD` and
   `ITS_SCAC`, and set `ITS_MOCK=0`.
3. `cd /data/projects/tms/docker && docker compose up -d its-api`
4. Open the ITS Terminal page: the badge should read LIVE. Add one real container and check the
   answer against tms.itslb.com before trusting the alerts.

Mocked rows are flagged `mock = true` in every `its_*` table and are ignored once live.

## Files

| What | Where |
|---|---|
| Service (container `tms-its-api`, port 8041) | `api/its/server.py` |
| ITS client, rate limits, token | `api/its/client.py` |
| Mocked ITS responses | `api/its/mock.py` |
| Watchlist and alerts | `api/its/watchlist.py` |
| Gate tracking and turn times | `api/its/gate.py` |
| DB helper | `api/its/db.py` |
| Mock-mode test suite | `api/its/mock_test.py` |
| Page | `ui/its.html` (sidebar: ITS Terminal) |
| Proxy `/its/` | nginx config in `ui/Dockerfile` |
| Compose service `its-api` | `docker/docker-compose.yml` |
| Credentials and `TMS_DATABASE_URL` | `docker/.env` (never in source) |
| Tables | `api/dispatch_api/migrations/017_its_api_state.sql`, `018_its_watchlist.sql`, `019_its_gate.sql` |
| Page test | `playwright/tests/its.spec.ts` |
| Docs | `api/its/docs/` (API guide PDF, `its-api-review.md`, this file) |

## API (JSON, under `/its/` through nginx)

The page is a thin client over these; the dispatch sheet can call the same endpoints.

- `GET /health`: mock or live, calls today, 429 count, paused, token expiry.
- `GET /containers/{number}`: one container. Watched containers answer from the last check at no
  cost to ITS; `?refresh=1` asks again; an unwatched container is looked up at ITS.
- `GET /watchlist`, `POST /watchlist {containers, note?, notifyEmail?}`,
  `POST /watchlist/{number} {note?, notifyEmail?}`, `DELETE /watchlist/{number}`,
  `POST /watchlist/check`, `POST /watchlist/seen {ids?}`, `POST /watchlist/settings {emailTo}`.
- `GET /gate?date=YYYY-MM-DD` (default: current shift), `POST /gate/check {date?}`.

Errors are `{error, code?}` with 400 (bad input), 404 (unknown), 429 (`rate_limited`),
502 (`its_error`), 503 (`not_configured`).

## How the ITS limits are enforced (client.py)

- Token saved in `its_api_tokens`, reused for its 30 days, renewed within a day of expiry or on a 401.
- Login: at most one per 30 seconds (last attempt time is in the database, so it holds across restarts).
- Calls: at most 10 per 10.5 seconds, one at a time.
- Same request within 10.5 minutes: not sent; the saved answer from `its_api_requests` is returned.
- 429: counted per day in `its_api_usage`, all calls held for 60 s (doubling to 15 min). At 20 in a
  day every call is refused until the next day. ITS's own cut-off is 100 in 24 hours.
- Watchlist and gate each poll every 15 minutes; neither interval can be set lower.

## Build log

- 2026-10-11: Created `api/its/docs/`. Saved the API guide PDF and `its-api-review.md`.
- 2026-10-11: Built the service, the three migrations (applied to tms_main), the page, the compose
  service, the nginx proxy (tms-ui rebuilt and restarted) and the sidebar link. Running with
  `ITS_MOCK=1`.
- 2026-10-11: Mock tests: `mock_test.py` 25 of 25 passed (chunking, rate window, duplicate-request
  cache, token reuse, login gap, six watchlist stories, container lookup, gate visits and turn
  time, load match, 429 count, back-off, daily stop). `its.spec.ts` 3 of 3 passed in a browser.
  APM (`/apm/`) and the main API (`/api/`) still answer after the UI restart.

## Not tested until ITS approves (everything that needs the real API)

- The real login: field names came from the guide, the account has never logged in through the API.
- Real response contents. Field names and ISO date format follow the guide's examples; real
  hold notes, spot values and nulls may differ from the mock.
- Times are treated as terminal local time (America/Los_Angeles); the guide does not say.
- Gate shift dates: the service assumes a shift day runs 06:00 to 03:00 and that hours before
  06:00 belong to the previous shift date (`ITS_GATE_OPEN_HOUR`, `ITS_GATE_CLOSE_HOUR`).
- Turn time assumes `gateTransDtTm` is the in-gate time when IN-GATE itself was missed between
  two 15-minute checks. A visit shorter than 15 minutes may only ever be seen once.
- What ITS really answers for an unknown container (guide: 404) and how a 429 looks.
- Email alerts: never sent on mocked data. The mail account currently refuses SMTP sign-in
  (SMTP AUTH is off in Microsoft 365), which also affects the APM watchlist emails.

## Known gaps

- `/its/` has no login of its own, the same as `/apm/`: anyone who can reach the TMS site can
  call it.
- Gate moves are matched to dispatch loads by container number for display only; nothing changes
  a load's status.
- Not built yet: vessel schedule, export booking, gate ticket, event history, demurrage quote by
  pickup date. ITS has no appointment API (appointments are made in eModal).
