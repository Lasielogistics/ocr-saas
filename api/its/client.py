"""ITS (Long Beach) TMS 2.0 API client.

Every call to ITS goes through request(), which is where ITS's limits are enforced (see
docs/its-api-review.md): one login per 30 seconds, 10 calls per 10 seconds, and never the same
request twice within 10 minutes. ITS answers a breach with a 429 and may end access after 100 of
those in 24 hours, so each 429 is counted and calls stop for the day at MAX_429_PER_DAY.

State that has to outlive a restart (the token, when each request was last sent, the 429 count)
is in tms_main; see api/dispatch_api/migrations/017_its_api_state.sql.

With ITS_MOCK on (the default until ITS approves API access) nothing leaves the server: the
same code path runs against mock.py.
"""

import collections
import datetime as dt
import hashlib
import json
import os
import threading
import time

import requests
from psycopg2.extras import Json

import db
import mock

BASE_URL = os.getenv("ITS_BASE_URL", "https://api.itslb.com/tms2").rstrip("/")
MOCK = os.getenv("ITS_MOCK", "1") != "0"
TERMINAL_CD = "ITS"

LOGIN_GAP = 30
WINDOW_SECONDS = 10.5
WINDOW_CALLS = 10
# ITS's rule is 10 minutes; live calls keep a little clear of it. Mock runs may shorten it.
DEDUPE_SECONDS = int(os.getenv("ITS_DEDUPE_SECONDS", "630"))
if not MOCK:
    DEDUPE_SECONDS = max(DEDUPE_SECONDS, 630)
MAX_429_PER_DAY = 20
TOKEN_REFRESH_MARGIN = dt.timedelta(days=1)
MAX_REF_BYTES = 500

_lock = threading.Lock()
_recent = collections.deque()
_backoff_until = 0.0
_backoff = 60


class ItsError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ItsNotConfigured(ItsError):
    pass


class ItsRateLimited(ItsError):
    pass


def scac():
    return (os.getenv("ITS_SCAC") or ("MOCK" if MOCK else "")).strip().upper()


def configured():
    return MOCK or bool(os.getenv("ITS_USERNAME") and os.getenv("ITS_PASSWORD"))


# ─── Limits ───────────────────────────────────────────────────────────────────

def _today():
    return db.now_local().date()


def _count(cur, column):
    cur.execute(
        f"""INSERT INTO its_api_usage (tenant_id, day, mock, {column}) VALUES (%s, %s, %s, 1)
            ON CONFLICT (tenant_id, day, mock) DO UPDATE
            SET {column} = its_api_usage.{column} + 1, updated_at = now()""",
        (db.tenant(cur), _today(), MOCK))


def _usage(cur):
    cur.execute("SELECT calls, rate_limited, last_429_at FROM its_api_usage WHERE tenant_id = %s AND day = %s AND mock = %s",
                (db.tenant(cur), _today(), MOCK))
    return cur.fetchone() or {"calls": 0, "rate_limited": 0, "last_429_at": None}


def _note_429(path):
    global _backoff_until, _backoff

    def save(cur):
        _count(cur, "rate_limited")
        cur.execute("UPDATE its_api_usage SET last_429_at = now() WHERE tenant_id = %s AND day = %s AND mock = %s",
                    (db.tenant(cur), _today(), MOCK))
        return _usage(cur)["rate_limited"]

    count = db.run(save)
    _backoff_until = time.time() + _backoff
    print(f"[its] 429 on {path}: {count} today, holding all calls for {_backoff}s", flush=True)
    _backoff = min(_backoff * 2, 900)


def _throttle():
    """Wait until another call fits in the 10-per-10-seconds window."""
    while True:
        now = time.time()
        while _recent and now - _recent[0] >= WINDOW_SECONDS:
            _recent.popleft()
        if len(_recent) < WINDOW_CALLS:
            _recent.append(now)
            return
        time.sleep(WINDOW_SECONDS - (now - _recent[0]) + 0.05)


def _may_call():
    if db.run(_usage)["rate_limited"] >= MAX_429_PER_DAY:
        raise ItsRateLimited(f"ITS returned {MAX_429_PER_DAY} rate-limit replies today, so calls are stopped until tomorrow", 429)
    wait = _backoff_until - time.time()
    if wait > 0:
        raise ItsRateLimited(f"Backing off after a rate-limit reply from ITS; next call in {int(wait) + 1}s", 429)


# ─── Transport ────────────────────────────────────────────────────────────────

def _send(method, path, params=None, body=None, token=None):
    """One HTTP exchange with ITS (or the mock). Returns (status, parsed JSON or None)."""
    db.run(lambda cur: _count(cur, "calls"))
    if MOCK:
        return mock.send(method, path, params, body)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    resp = requests.request(method, BASE_URL + path, params=params, json=body, headers=headers, timeout=30)
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data


# ─── Token ────────────────────────────────────────────────────────────────────

def _expiry(data):
    seconds = data.get("expires_in")
    if seconds:
        return dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(seconds))
    try:  # '2/1/2020 8:02:42 PM +00:00'
        return dt.datetime.strptime(data[".expires"], "%m/%d/%Y %I:%M:%S %p %z")
    except (KeyError, ValueError):
        return dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=29)


def _token(force=False):
    def load(cur):
        cur.execute("SELECT access_token, expires_at, last_login_at FROM its_api_tokens WHERE tenant_id = %s AND mock = %s",
                    (db.tenant(cur), MOCK))
        return cur.fetchone()

    row = db.run(load)
    now = dt.datetime.now(dt.timezone.utc)
    if row and row["access_token"] and not force and row["expires_at"] - now > TOKEN_REFRESH_MARGIN:
        return row["access_token"]

    if not configured():
        raise ItsNotConfigured("ITS_USERNAME and ITS_PASSWORD are not set in docker/.env")
    if row and row["last_login_at"]:
        wait = LOGIN_GAP + 1 - (now - row["last_login_at"]).total_seconds()
        if wait > 0:
            time.sleep(wait)

    def attempt(cur):  # saved before sending, so a failed login still holds the next one back
        cur.execute(
            """INSERT INTO its_api_tokens (tenant_id, mock, last_login_at) VALUES (%s, %s, now())
               ON CONFLICT (tenant_id, mock) DO UPDATE SET last_login_at = now(), updated_at = now()""",
            (db.tenant(cur), MOCK))

    db.run(attempt)
    _throttle()
    status, data = _send("POST", "/Account/Login", body={
        "userName": os.getenv("ITS_USERNAME", ""), "password": os.getenv("ITS_PASSWORD", ""), "terminalCd": TERMINAL_CD})
    if status == 429:
        _note_429("/Account/Login")
        raise ItsRateLimited("ITS rate-limited the login", 429)
    if status != 200 or not (data or {}).get("access_token"):
        raise ItsError(f"ITS login failed (HTTP {status})", status)

    def save(cur):
        cur.execute("UPDATE its_api_tokens SET access_token = %s, expires_at = %s, obtained_at = now(), updated_at = now() "
                    "WHERE tenant_id = %s AND mock = %s", (data["access_token"], _expiry(data), db.tenant(cur), MOCK))

    db.run(save)
    print("[its] logged in, token saved", flush=True)
    return data["access_token"]


# ─── Requests ─────────────────────────────────────────────────────────────────

def _hash(method, path, params, body):
    raw = json.dumps([MOCK, method, path, params, body], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def request(method, path, params=None, body=None):
    """Call ITS. Returns {status, data, cached, sentAt}; data is None on a 404.

    An identical request sent within the last ten minutes is answered from what ITS said then.
    """
    global _backoff
    key = _hash(method, path, params, body)

    def recent(cur):
        cur.execute("SELECT status, response, sent_at FROM its_api_requests "
                    "WHERE tenant_id = %s AND request_hash = %s AND sent_at > now() - make_interval(secs => %s)",
                    (db.tenant(cur), key, DEDUPE_SECONDS))
        return cur.fetchone()

    def remember(cur, status, data):
        cur.execute(
            """INSERT INTO its_api_requests (tenant_id, request_hash, method, path, status, response, sent_at)
               VALUES (%s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (tenant_id, request_hash) DO UPDATE
               SET status = EXCLUDED.status, response = EXCLUDED.response, sent_at = now()""",
            (db.tenant(cur), key, method, path, status, Json(data) if data is not None else None))
        cur.execute("DELETE FROM its_api_requests WHERE sent_at < now() - interval '1 day'")

    with _lock:
        row = db.run(recent)
        if row:
            if row["status"] not in (200, 404):
                raise ItsError(f"ITS answered HTTP {row['status']} to this same request at "
                               f"{row['sent_at'].astimezone(db.TERMINAL_TZ):%H:%M}; it can be retried ten minutes after that", row["status"])
            return {"status": row["status"], "data": row["response"], "cached": True, "sentAt": db.iso(row["sent_at"])}

        _may_call()
        token = _token()
        _throttle()
        try:
            status, data = _send(method, path, params, body, token)
        except requests.RequestException as e:
            # ITS may have received it before the connection failed, so it still counts as sent
            db.run(lambda cur: remember(cur, 0, None))
            raise ItsError(f"ITS could not be reached: {e}"[:200], 0)
        if status == 401:
            # The token was revoked early. A new login, then the request once more; ITS has not
            # counted the refused one as a request it answered.
            token = _token(force=True)
            _throttle()
            status, data = _send(method, path, params, body, token)
        if status == 429:
            _note_429(path)
            raise ItsRateLimited("ITS rate-limited this request", 429)

        db.run(lambda cur: remember(cur, status, data))
        if status not in (200, 404):
            raise ItsError(f"ITS answered HTTP {status} for {path}", status)
        _backoff = 60
        return {"status": status, "data": data if status == 200 else None, "cached": False,
                "sentAt": db.iso(dt.datetime.now(dt.timezone.utc))}


# ─── Endpoints ────────────────────────────────────────────────────────────────

def _chunks(refs):
    """Comma lists of at most MAX_REF_BYTES each."""
    chunk, size = [], 0
    for ref in refs:
        extra = len(ref) + (1 if chunk else 0)
        if chunk and size + extra > MAX_REF_BYTES:
            yield chunk
            chunk, size, extra = [], 0, len(ref)
        chunk.append(ref)
        size += extra
    if chunk:
        yield chunk


def container_availability(containers):
    """What ITS says about each container: {containers, cached, sentAt}.

    Containers ITS does not know are simply absent. cached means at least part of the answer is
    what ITS said to the same question within the last ten minutes (at sentAt).
    """
    found, cached, sent_at = [], False, None
    for chunk in _chunks(sorted({c.strip().upper() for c in containers if c and c.strip()})):
        answer = request("POST", "/Import/ContainerAvailability", body={"refType": "CN", "refNums": ",".join(chunk)})
        found.extend((answer["data"] or {}).get("containerAvailabilities") or [])
        cached = cached or answer["cached"]
        sent_at = min(sent_at, answer["sentAt"]) if sent_at else answer["sentAt"]
    return {"containers": found, "cached": cached, "sentAt": sent_at}


def gate_transactions(shift_date):
    """Every gate move for our SCAC on one shift date: {transactions, cached, sentAt}."""
    if not scac():
        raise ItsNotConfigured("ITS_SCAC is not set in docker/.env")
    answer = request("GET", "/Gate/GateTransaction",
                     params={"truckingCoScac": scac(), "gateTransDate": shift_date.strftime("%m/%d/%Y")})
    return {"transactions": (answer["data"] or {}).get("gateTransactions") or [],
            "cached": answer["cached"], "sentAt": answer["sentAt"]}


def status(_body=None):
    def load(cur):
        usage = _usage(cur)
        cur.execute("SELECT expires_at, obtained_at FROM its_api_tokens WHERE tenant_id = %s AND mock = %s AND access_token IS NOT NULL",
                    (db.tenant(cur), MOCK))
        return usage, cur.fetchone()

    usage, token = db.run(load)
    return {
        "mock": MOCK,
        "configured": configured(),
        "scac": scac(),
        "baseUrl": BASE_URL,
        "callsToday": usage["calls"],
        "rateLimitedToday": usage["rate_limited"],
        "rateLimitCap": MAX_429_PER_DAY,
        "paused": usage["rate_limited"] >= MAX_429_PER_DAY,
        "backoffSeconds": max(0, int(_backoff_until - time.time())),
        "tokenExpiresAt": db.iso(token["expires_at"]) if token else None,
    }
