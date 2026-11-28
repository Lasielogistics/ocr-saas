"""History of what slots TERMPoint offered, kept in tms_main.

See api/dispatch_api/migrations/011_termpoint_slot_history.sql for the tables. Recording is
best effort: a database problem must never fail a slot lookup or a booking.
"""

import hashlib
import os
import re
import threading

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:  # server still serves slots without the history
    psycopg2 = None

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://tms:tms_secret_password@tms-postgres:5432/tms_main")

_SLOT_RE = re.compile(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})(?:\s*\((\d+)\))?")
_START_RE = re.compile(r"(\d{1,2}:\d{2})")

_conn = None
_tenant_id = None
# One connection shared by request threads and the auto-book worker
_lock = threading.RLock()


def _connection():
    global _conn
    if psycopg2 is None:
        raise RuntimeError("psycopg2 is not installed")
    if _conn is None or _conn.closed:
        _conn = psycopg2.connect(DATABASE_URL, connect_timeout=3)
    return _conn


def _reset():
    global _conn
    try:
        if _conn is not None:
            _conn.close()
    except Exception:
        pass
    _conn = None


def _tenant(cur):
    """The APM account belongs to one tenant; APM_TENANT_ID names it once there are several."""
    global _tenant_id
    if _tenant_id is None:
        _tenant_id = os.getenv("APM_TENANT_ID")
        if not _tenant_id:
            cur.execute("SELECT id FROM tenants ORDER BY created_at LIMIT 1")
            _tenant_id = str(cur.fetchone()["id"])
    return _tenant_id


def parse_slot(slot):
    """Split a slot from handle_slots into start, end and count."""
    label = slot.get("time") or ""
    start = end = None
    count = slot.get("available")
    m = _SLOT_RE.search(label)
    if m:
        start, end = m.group(1), m.group(2)
        if count is None and m.group(3) is not None:
            count = int(m.group(3))
    else:
        m = _START_RE.search(label)
        if m:
            start = m.group(1)
    return {
        "start": start,
        "end": end,
        "label": label,
        "schedule_id": str(slot.get("id") or "") or None,
        "count": count if isinstance(count, int) else None,
    }


def record(date, appt_type, container, terminal, slots, source="manual"):
    """Store one lookup. Returns the check id, or None if it could not be stored."""
    with _lock:
        return _record(date, appt_type, container, terminal, slots, source)


def _record(date, appt_type, container, terminal, slots, source):
    try:
        parsed = sorted(
            (s for s in (parse_slot(x) for x in slots) if s["start"]),
            key=lambda s: s["start"].zfill(5),
        )
        digest = hashlib.sha1(
            "|".join(f'{s["start"]}={s["count"]}' for s in parsed).encode()
        ).hexdigest()
        counts = [s["count"] for s in parsed if s["count"] is not None]
        container = (container or "").strip().upper() or None
        source = source if source in ("manual", "autobook") else "manual"

        conn = _connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            tenant = _tenant(cur)
            cur.execute(
                """
                SELECT id, slots_hash FROM termpoint_slot_checks
                WHERE tenant_id = %s AND container_num IS NOT DISTINCT FROM %s
                  AND appt_type = %s AND appt_date = %s
                ORDER BY last_seen_at DESC LIMIT 1
                """,
                (tenant, container, appt_type, date),
            )
            last = cur.fetchone()
            if last and last["slots_hash"] == digest:
                cur.execute(
                    "UPDATE termpoint_slot_checks SET last_seen_at = now(), check_count = check_count + 1 WHERE id = %s",
                    (last["id"],),
                )
                check_id = last["id"]
            else:
                cur.execute(
                    """
                    INSERT INTO termpoint_slot_checks
                        (tenant_id, terminal, container_num, appt_type, appt_date, source,
                         slot_count, total_available, slots_hash)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (tenant, terminal or None, container, appt_type, date, source,
                     len(parsed), sum(counts) if counts else None, digest),
                )
                check_id = cur.fetchone()["id"]
                for s in parsed:
                    cur.execute(
                        """
                        INSERT INTO termpoint_slot_availability
                            (check_id, tenant_id, slot_start, slot_end, slot_label,
                             slot_schedule_id, available_count)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (check_id, tenant, s["start"], s["end"], s["label"], s["schedule_id"], s["count"]),
                    )
        conn.commit()
        return str(check_id)
    except Exception as e:
        print(f"[slot-history] not recorded: {e}", flush=True)
        _reset()
        return None


def history(container, limit=500):
    """Every distinct answer the terminal gave for one container, newest first."""
    container = (container or "").strip().upper()
    if not container:
        raise Exception("container is required")
    limit = max(1, min(int(limit or 500), 2000))
    with _lock:
        rows = _history_rows(container, limit)
    return _shape(container, rows)


def _history_rows(container, limit):
    try:
        conn = _connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT c.id, c.terminal, c.container_num, c.appt_type, c.appt_date, c.source,
                       c.slot_count, c.total_available, c.first_seen_at, c.last_seen_at, c.check_count,
                       COALESCE((
                           SELECT json_agg(json_build_object(
                                      'start', to_char(a.slot_start, 'HH24:MI'),
                                      'end', to_char(a.slot_end, 'HH24:MI'),
                                      'available', a.available_count)
                                  ORDER BY a.slot_start)
                           FROM termpoint_slot_availability a WHERE a.check_id = c.id
                       ), '[]'::json) AS slots
                FROM termpoint_slot_checks c
                WHERE c.tenant_id = %s AND c.container_num = %s
                ORDER BY c.appt_date DESC, c.last_seen_at DESC
                LIMIT %s
                """,
                (_tenant(cur), container, limit),
            )
            rows = cur.fetchall()
        conn.commit()
    except Exception:
        _reset()
        raise
    return rows


def _shape(container, rows):
    checks = [{
        "id": str(r["id"]),
        "terminal": r["terminal"],
        "type": r["appt_type"],
        "date": r["appt_date"].isoformat(),
        "source": r["source"],
        "slotCount": r["slot_count"],
        "totalAvailable": r["total_available"],
        "firstSeen": r["first_seen_at"].isoformat(),
        "lastSeen": r["last_seen_at"].isoformat(),
        "checkCount": r["check_count"],
        "slots": r["slots"],
    } for r in rows]
    return {"container": container, "checks": checks}
