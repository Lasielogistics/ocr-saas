"""Database access for the ITS service: one connection to tms_main, shared by every thread.

DATABASE_URL comes from the environment (docker/.env); there is no default on purpose.
"""

import datetime as dt
import os
import threading

import psycopg2
from psycopg2.extras import RealDictCursor

try:
    from zoneinfo import ZoneInfo
    TERMINAL_TZ = ZoneInfo(os.getenv("ITS_TZ", "America/Los_Angeles"))
except Exception:  # no tzdata in the image
    TERMINAL_TZ = dt.timezone(dt.timedelta(hours=-8))

_lock = threading.RLock()
_conn = None
_tenant_id = None


def _connection():
    global _conn
    if _conn is None or _conn.closed:
        url = os.getenv("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is not set for the ITS service")
        _conn = psycopg2.connect(url, connect_timeout=3)
    return _conn


def run(fn):
    """Run fn(cursor) in its own transaction."""
    global _conn
    with _lock:
        try:
            conn = _connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                result = fn(cur)
            conn.commit()
            return result
        except Exception:
            try:
                if _conn is not None:
                    _conn.close()
            except Exception:
                pass
            _conn = None
            raise


def tenant(cur):
    """The ITS account belongs to one tenant; ITS_TENANT_ID names it once there are several."""
    global _tenant_id
    if _tenant_id is None:
        _tenant_id = os.getenv("ITS_TENANT_ID")
        if not _tenant_id:
            cur.execute("SELECT id FROM tenants ORDER BY created_at LIMIT 1")
            _tenant_id = str(cur.fetchone()["id"])
    return _tenant_id


def now_local():
    return dt.datetime.now(TERMINAL_TZ)


def parse_dt(value):
    """An ITS date/time ('2023-06-01T09:41:17', terminal local time) as an aware datetime."""
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=TERMINAL_TZ)


def parse_date(value):
    parsed = parse_dt(value)
    return parsed.date() if parsed else None


def iso(value):
    return value.isoformat() if value else None
