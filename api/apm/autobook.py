"""Server-side auto-book: searches that keep looking for a slot and book it.

Searches are rows in termpoint_autobook_searches (see
api/dispatch_api/migrations/012_termpoint_autobook.sql). A single worker thread runs every
search that is due, so they carry on with no browser open and resume after a restart.
"""

import datetime as dt
import json
import os
import threading
import time
import traceback

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor, Json
except ImportError:
    psycopg2 = None

try:
    from zoneinfo import ZoneInfo
    TERMINAL_TZ = ZoneInfo(os.getenv("APM_TZ", "America/Los_Angeles"))
except Exception:  # no tzdata in the image
    TERMINAL_TZ = dt.timezone(dt.timedelta(hours=-8))

import slot_history

MAX_LOGS = 50
MAX_BACKOFF = 600
POLL_SECONDS = 5
MODES = ("first", "slot", "range")

_lock = threading.RLock()
_conn = None
_slots_fn = None
_create_fn = None
_auth_rejected_fn = None
_appointments_fn = None
_manage_fn = None


# ─── Database ─────────────────────────────────────────────────────────────────

def _connection():
    global _conn
    if psycopg2 is None:
        raise RuntimeError("psycopg2 is not installed")
    if _conn is None or _conn.closed:
        _conn = psycopg2.connect(slot_history.DATABASE_URL, connect_timeout=3)
    return _conn


def _db(fn):
    """Run fn(cursor) in its own transaction. One connection, shared by the worker and the API."""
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


def _public(row):
    iso = lambda v: v.isoformat() if v else None
    return {
        "id": str(row["id"]),
        "container": row["container_num"],
        "type": row["appt_type"],
        "mode": row["mode"],
        "config": row["config"],
        "retryBase": row["retry_base"],
        "useExpBackoff": row["use_exp_backoff"],
        "status": row["status"],
        "runUntil": row["run_until"],
        "expiresAt": iso(row["expires_at"]),
        "attemptCount": row["attempt_count"],
        "nextRunAt": iso(row["next_run_at"]),
        "lastRunAt": iso(row["last_run_at"]),
        "appointmentId": row["appointment_id"],
        "bookedDate": iso(row["booked_date"]),
        "bookedTime": row["booked_time"].strftime("%H:%M") if row["booked_time"] else None,
        "logs": row["logs"],
        "createdAt": iso(row["created_at"]),
    }


def _log_entry(msg, kind="info"):
    return {"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "msg": msg, "type": kind}


def _append_logs(cur, search_id, entries):
    """Add log entries, keeping only the newest MAX_LOGS."""
    if not entries:
        return
    cur.execute(
        """
        UPDATE termpoint_autobook_searches
        SET logs = COALESCE((
            SELECT jsonb_agg(e ORDER BY ord)
            FROM (
                SELECT e, ord FROM jsonb_array_elements(logs || %s::jsonb) WITH ORDINALITY AS t(e, ord)
                ORDER BY ord DESC LIMIT %s
            ) kept
        ), '[]'::jsonb)
        WHERE id = %s
        """,
        (json.dumps(entries), MAX_LOGS, search_id),
    )


# ─── API (called from the HTTP handler) ───────────────────────────────────────

def _settings(body):
    """Validate the settings a search can be added or edited with."""
    mode = body.get("mode")
    if mode not in MODES:
        raise Exception("mode must be one of: " + ", ".join(MODES))
    config = body.get("config") or {}
    needed = {"first": ["fromDate"], "slot": ["targetDate", "targetTime"],
              "range": ["fromDate", "fromTime", "toDate", "toTime"]}[mode]
    missing = [k for k in needed if not config.get(k)]
    if missing:
        raise Exception("missing: " + ", ".join(missing))
    for k in ("fromDate", "toDate", "targetDate"):
        if config.get(k):
            dt.date.fromisoformat(config[k])

    run_until = body.get("runUntil") or "until_booked"
    if run_until not in ("until_booked", "day", "hours"):
        raise Exception("runUntil must be until_booked, day or hours")
    expires_at = None
    if run_until != "until_booked":
        if not body.get("expiresAt"):
            raise Exception("expiresAt is required unless running until booked")
        expires_at = dt.datetime.fromisoformat(str(body["expiresAt"]).replace("Z", "+00:00"))
        if expires_at.tzinfo is None:
            raise Exception("expiresAt needs a timezone")

    retry_base = max(15, min(int(body.get("retryBase") or 60), 3600))
    return {
        "appt_type": body.get("type") or "IP",
        "mode": mode,
        "config": config,
        "retry_base": retry_base,
        "use_exp_backoff": bool(body.get("useExpBackoff")),
        "run_until": run_until,
        "expires_at": expires_at,
    }


def add(body):
    container = (body.get("container") or "").strip().upper()
    if not container:
        raise Exception("container is required")
    v = _settings(body)

    def run(cur):
        cur.execute(
            """
            INSERT INTO termpoint_autobook_searches
                (tenant_id, container_num, appt_type, mode, config, retry_base, use_exp_backoff,
                 run_until, expires_at, logs)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *
            """,
            (slot_history._tenant(cur), container, v["appt_type"], v["mode"], Json(v["config"]),
             v["retry_base"], v["use_exp_backoff"], v["run_until"], v["expires_at"],
             Json([_log_entry("Search added", "info")])),
        )
        return _public(cur.fetchone())

    return {"search": _db(run)}


def update(body):
    """Change the settings of a search that is still running. It runs again straight away."""
    v = _settings(body)

    def run(cur):
        cur.execute(
            """
            UPDATE termpoint_autobook_searches
            SET appt_type = %s, mode = %s, config = %s, retry_base = %s, use_exp_backoff = %s,
                run_until = %s, expires_at = %s, next_run_at = now()
            WHERE id = %s AND status = 'searching' RETURNING id
            """,
            (v["appt_type"], v["mode"], Json(v["config"]), v["retry_base"], v["use_exp_backoff"],
             v["run_until"], v["expires_at"], body.get("id")),
        )
        if not cur.fetchone():
            raise Exception("This search is no longer running, so it cannot be changed")
        _append_logs(cur, body.get("id"), [_log_entry("Search settings changed", "info")])

    _db(run)
    return list_searches()


def list_searches(_body=None):
    def run(cur):
        cur.execute(
            "SELECT * FROM termpoint_autobook_searches WHERE tenant_id = %s ORDER BY created_at",
            (slot_history._tenant(cur),),
        )
        return [_public(r) for r in cur.fetchall()]

    return {"searches": _db(run)}


def stop(body):
    def run(cur):
        cur.execute(
            "UPDATE termpoint_autobook_searches SET status = 'stopped' WHERE id = %s AND status = 'searching' RETURNING id",
            (body.get("id"),),
        )
        if cur.fetchone():
            _append_logs(cur, body.get("id"), [_log_entry("Stopped by user", "retry")])

    _db(run)
    return list_searches()


def remove(body):
    _db(lambda cur: cur.execute("DELETE FROM termpoint_autobook_searches WHERE id = %s", (body.get("id"),)))
    return list_searches()


# ─── Finding a slot ───────────────────────────────────────────────────────────
#
# The terminal's date is a work day, not a calendar day: it runs from the morning through to
# about 7 AM the next morning, so "10/13 03:00" at the terminal is 3 AM on 10/14. Searches are
# described in real calendar dates and times. Slots are looked up and booked under the
# terminal's date, and (terminal date, start) is what every booking call below is given.

OVERNIGHT_END = 7 * 60  # slots starting before 07:00 belong to the next calendar day


def _minutes(hhmm):
    h, m = str(hhmm).split(":")[:2]
    return int(h) * 60 + int(m)


def _real_day(gate_day, start):
    """Calendar date of a slot the terminal files under gate_day."""
    return gate_day + dt.timedelta(days=1) if start and _minutes(start) < OVERNIGHT_END else gate_day


def _when(gate_day, start):
    """A slot as a person would say it, noting the terminal's date when it differs."""
    real = _real_day(gate_day, start)
    text = f"{real.strftime('%a %m/%d')} {start}"
    return text if real == gate_day else f"{text} (terminal date {gate_day.strftime('%m/%d')})"


def _gate_slots(gate_day, search):
    """Bookable slots the terminal files under one of its dates: [(start 'HH:MM', minutes)]."""
    cache = search.setdefault("_gate", {})
    if gate_day in cache:
        return cache[gate_day]
    data = _slots_fn({
        "date": gate_day.isoformat(),
        "type": search["appt_type"],
        "container": search["container_num"],
        "source": "autobook",
    })
    out = []
    seen = []
    search.setdefault("_seen", []).append({"date": gate_day.isoformat(), "slots": seen})
    for raw in data.get("slots", []):
        s = slot_history.parse_slot(raw)
        if not s["start"]:
            continue
        seen.append({"start": s["start"].zfill(5), "end": s["end"], "available": s["count"]})
        if s["count"] is not None:
            is_open = s["count"] > 0
        else:
            # Empties need a real count; other moves only list slots the container can take
            is_open = search["appt_type"] not in ("MD", "MP")
        if is_open:
            start = s["start"].zfill(5)
            out.append((start, _minutes(start)))
    cache[gate_day] = out
    return out


def _open_slots(day, search):
    """Bookable slots on one calendar day, earliest first: [(start, minutes, terminal date)]."""
    previous = day - dt.timedelta(days=1)
    early = [(s, m, previous) for s, m in _gate_slots(previous, search) if m < OVERNIGHT_END]
    rest = [(s, m, day) for s, m in _gate_slots(day, search) if m >= OVERNIGHT_END]
    return sorted(early + rest, key=lambda x: x[1])


def _today():
    return dt.datetime.now(TERMINAL_TZ).date()


def _find_first(search, log):
    start = max(dt.date.fromisoformat(search["config"]["fromDate"]), _today())
    log(f"Scanning 7 days from {start.isoformat()}...")
    for i in range(8):
        slots = _open_slots(start + dt.timedelta(days=i), search)
        if slots:
            return slots[0][2], slots[0][0]
    log("No slots found in 7 days")
    return None


def _latest_on_earlier_days(search, base, days, log, window=None):
    for i in range(1, days + 1):
        day = base - dt.timedelta(days=i)
        if day < _today():
            break
        slots = _open_slots(day, search)
        if window:
            slots = [s for s in slots if window[0] <= s[1] <= window[1]]
        if slots:
            log(f"Found earlier slot: {_when(slots[-1][2], slots[-1][0])}")
            return slots[-1][2], slots[-1][0]
    return None


def _find_specific(search, log):
    cfg = search["config"]
    day = dt.date.fromisoformat(cfg["targetDate"])
    target = _minutes(cfg["targetTime"])
    slots = _open_slots(day, search)
    for start, mins, gate_day in slots:
        if mins == target:
            log(f"Exact slot {start} available!")
            return gate_day, start
    if not cfg.get("acceptEarlier"):
        log(f"Target slot {cfg['targetTime']} unavailable, not accepting earlier")
        return None
    earlier = [s for s in slots if s[1] < target]
    if earlier:
        log(f"Accepting earlier: {earlier[-1][0]}")
        return earlier[-1][2], earlier[-1][0]
    log("No earlier slots that day, scanning previous days...")
    found = _latest_on_earlier_days(search, day, 7, log)
    if not found:
        log("No earlier slots found")
    return found


def _find_range(search, log):
    cfg = search["config"]
    first = dt.date.fromisoformat(cfg["fromDate"])
    last = dt.date.fromisoformat(cfg["toDate"])
    lo, hi = _minutes(cfg["fromTime"]), _minutes(cfg["toTime"])
    day = max(first, _today())
    while day <= last:
        # The time window applies to every day in the range, not just its two ends
        for start, mins, gate_day in _open_slots(day, search):
            if lo <= mins <= hi:
                return gate_day, start
        day += dt.timedelta(days=1)
    log("No slots in window")
    if cfg.get("checkEarlier"):
        log("Checking earlier days...")
        return _latest_on_earlier_days(search, first, 3, log, (lo, hi))
    return None


_FINDERS = {"first": _find_first, "slot": _find_specific, "range": _find_range}

# Cancelled and rejected appointments do not hold the container
_DEAD_STATUSES = ("X", "R")


def _existing_appointment(search, day):
    """The live appointment the terminal already holds for this container and move, if any."""
    today = _today()
    # The terminal answers a wide date range with nothing at all, so ask in two-week windows:
    # the coming fortnight, plus the day about to be booked if that is further out.
    windows = [(today, today + dt.timedelta(days=13))]
    if day > windows[0][1]:
        windows.append((day - dt.timedelta(days=1), day + dt.timedelta(days=1)))
    for start, end in windows:
        data = _appointments_fn({"from": start.isoformat(), "to": end.isoformat()})
        for a in data.get("appointments", []):
            if (a.get("container_Num") or "").strip().upper() != search["container_num"]:
                continue
            if a.get("apptType_Cd") != search["appt_type"] or a.get("apptStatus_Cd") in _DEAD_STATUSES:
                continue
            return a
    return None


def _appointment_slot(appt):
    """(date, 'HH:MM') of an appointment from the terminal's list."""
    return dt.date.fromisoformat(appt["gateAppt_Dt"]), (appt.get("gateApptStart_Tm") or "")[:5]


def _already_good(search, appt, found):
    """Whether the appointment the container holds is as good as the slot just found."""
    held = _appointment_slot(appt)
    held_key = (_real_day(*held), _minutes(held[1]) if held[1] else 0)
    found_key = (_real_day(*found), _minutes(found[1]))
    if held_key == found_key:
        return True
    cfg = search["config"]
    if search["mode"] == "first":
        # Only an earlier slot is an improvement
        return held_key <= found_key
    if search["mode"] == "range":
        in_days = dt.date.fromisoformat(cfg["fromDate"]) <= held_key[0] <= dt.date.fromisoformat(cfg["toDate"])
        return in_days and _minutes(cfg["fromTime"]) <= held_key[1] <= _minutes(cfg["toTime"])
    # Specific slot: nothing beats the target itself; otherwise the closer of two earlier slots wins
    target = (dt.date.fromisoformat(cfg["targetDate"]), _minutes(cfg["targetTime"]))
    if held_key == target:
        return True
    if found_key == target:
        return False
    return found_key <= held_key <= target


def _reschedule(search, attempt, appt, found, entries, log):
    """Move the appointment the container holds to the slot found. True when it moved."""
    day, start = found
    held = _appointment_slot(appt)
    log(f"Moving appointment #{appt.get('gateAppt_Id')} from {_when(*held)} to {_when(day, start)}...")
    try:
        result = _manage_fn({
            "gateAppt_Id": appt.get("gateAppt_Id"),
            "gateApptStart_Tm": start,
            "gateAppt_Dt": day.isoformat(),
            "apptType_Cd": search["appt_type"],
            # The search's plate, else the one already on the appointment, so a move never drops it
            "truckPlate_Nbr": (search["config"].get("truckPlate") or appt.get("truckPlate_Nbr") or "").strip().upper(),
        })
        detail = "; ".join(m.get("desc") or "" for m in result.get("messages", []))
    except Exception as e:
        detail = str(e)
    # Trust what the terminal now holds, not the answer to the request
    try:
        now_held = _existing_appointment(search, day)
    except Exception as e:
        log(f"Reschedule sent but the result could not be checked: {e}", "error")
        return False
    if now_held and _appointment_slot(now_held) == (day, start):
        _finish_with_appointment(search, attempt, now_held, entries, "RESCHEDULED")
        return True
    log(f"Reschedule failed: {detail or 'the terminal kept the old appointment'}", "error")
    return False


def _finish_with_appointment(search, attempt, appt, entries, note):
    """Close the search against an appointment the terminal holds."""
    sid = search["id"]
    day = dt.date.fromisoformat(appt["gateAppt_Dt"])
    start = (appt.get("gateApptStart_Tm") or "")[:5] or None
    entries.append(_log_entry(f"{note}: #{appt.get('gateAppt_Id')} on {_when(day, start)}", "success"))
    _db(lambda cur: _save_run(cur, search, attempt, "booked", (day, start)))
    _finish(
        sid, "booked", entries,
        ", appointment_id = %s, booked_date = %s, booked_time = %s, attempt_count = %s, last_run_at = now()",
        (str(appt.get("gateAppt_Id")), _real_day(day, start), start, attempt),
    )


def _last_useful_day(search):
    """After this date the search can no longer find what it was asked for."""
    cfg = search["config"]
    if search["mode"] == "slot":
        return dt.date.fromisoformat(cfg["targetDate"])
    if search["mode"] == "range":
        return dt.date.fromisoformat(cfg["toDate"])
    return None


# ─── Worker ───────────────────────────────────────────────────────────────────

def _retry_delay(search, attempt):
    base = search["retry_base"]
    if not search["use_exp_backoff"]:
        return base
    return min(base * 2 ** (attempt - 1), MAX_BACKOFF)


def _finish(search_id, status, entries, extra_sql="", extra_args=()):
    def run(cur):
        cur.execute(
            f"UPDATE termpoint_autobook_searches SET status = %s {extra_sql} WHERE id = %s AND status = 'searching'",
            (status, *extra_args, search_id),
        )
        _append_logs(cur, search_id, entries)

    _db(run)


def _save_run(cur, search, attempt, outcome, picked):
    """One row per cycle: what the terminal offered and what the run did with it."""
    by_day = {}
    for gate in search.get("_seen", []):
        gate_day = dt.date.fromisoformat(gate["date"])
        by_day.setdefault(gate_day, [])
        for slot in gate["slots"]:
            real = _real_day(gate_day, slot["start"])
            entry = dict(slot)
            if real != gate_day:
                entry["terminalDate"] = gate_day.isoformat()
            by_day.setdefault(real, []).append(entry)
    results = [{"date": day.isoformat(), "slots": sorted(by_day[day], key=lambda s: s["start"])} for day in sorted(by_day)]
    slots = [s for day in results for s in day["slots"]]
    if picked and picked[1]:
        picked = (_real_day(picked[0], picked[1]), picked[1])
    counts = [s["available"] for s in slots if s["available"] is not None]
    # Never let the history stop a search from being rescheduled or marked booked
    cur.execute("SAVEPOINT autobook_run")
    try:
        _insert_run(cur, search, attempt, outcome, picked, results, slots, counts)
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT autobook_run")
        print(f"[autobook] run not recorded: {e}", flush=True)


def _insert_run(cur, search, attempt, outcome, picked, results, slots, counts):
    cur.execute(
        """
        INSERT INTO termpoint_autobook_runs
            (tenant_id, search_id, container_num, appt_type, mode, attempt, outcome,
             slot_count, total_available, picked_date, picked_time, results)
        VALUES (%s, (SELECT id FROM termpoint_autobook_searches WHERE id = %s),
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (search["tenant_id"], search["id"], search["container_num"], search["appt_type"],
         search["mode"], attempt, outcome, len(slots), sum(counts) if counts else None,
         picked[0] if picked else None, picked[1] if picked else None, Json(results)),
    )


def runs(container, limit=300):
    """Recent auto-book runs for one container, newest first."""
    container = (container or "").strip().upper()
    limit = max(1, min(int(limit or 300), 2000))

    def run(cur):
        cur.execute(
            """
            SELECT id, search_id, appt_type, mode, attempt, outcome, slot_count, total_available,
                   picked_date, picked_time, results, ran_at
            FROM termpoint_autobook_runs
            WHERE tenant_id = %s AND container_num = %s
            ORDER BY ran_at DESC LIMIT %s
            """,
            (slot_history._tenant(cur), container, limit),
        )
        return [{
            "id": str(r["id"]),
            "searchId": str(r["search_id"]) if r["search_id"] else None,
            "type": r["appt_type"],
            "mode": r["mode"],
            "attempt": r["attempt"],
            "outcome": r["outcome"],
            "slotCount": r["slot_count"],
            "totalAvailable": r["total_available"],
            "pickedDate": r["picked_date"].isoformat() if r["picked_date"] else None,
            "pickedTime": r["picked_time"].strftime("%H:%M") if r["picked_time"] else None,
            "results": r["results"],
            "ranAt": r["ran_at"].isoformat(),
        } for r in cur.fetchall()]

    return _db(run)


def run_cycle(search):
    """One attempt for one search: look for a slot and book it if there is one."""
    sid = search["id"]
    entries = []
    log = lambda msg, kind="info": entries.append(_log_entry(msg, kind))
    now = dt.datetime.now(dt.timezone.utc)

    if search["expires_at"] and now >= search["expires_at"]:
        _finish(sid, "expired", [_log_entry("Time limit reached, search ended", "retry")])
        return
    last_day = _last_useful_day(search)
    if last_day and last_day < _today():
        _finish(sid, "expired", [_log_entry("Target date has passed, search ended", "retry")])
        return

    attempt = search["attempt_count"] + 1
    log(f"[{attempt}] Checking slots...", "running")
    found = None
    picked = None
    outcome = "no_slot"
    search["_seen"] = []
    search["_gate"] = {}
    try:
        found = _FINDERS[search["mode"]](search, log)
    except Exception as e:
        log(f"Error: {e}", "error")
        outcome = "error"
        if getattr(getattr(e, "response", None), "status_code", None) in (401, 403) and _auth_rejected_fn:
            _auth_rejected_fn()

    if found:
        day, start = found
        # Stop and Remove can land while the terminal was being queried
        still_wanted = _db(lambda cur: (
            cur.execute("SELECT status FROM termpoint_autobook_searches WHERE id = %s", (sid,)),
            cur.fetchone(),
        )[1])
        if not still_wanted or still_wanted["status"] != "searching":
            return
        # A second booking for a container that already has one is never wanted, and the
        # terminal does not always echo a new appointment back, so ask it what it holds.
        try:
            existing = _existing_appointment(search, day)
        except Exception as e:
            existing = None
            found = None
            outcome = "error"
            log(f"Could not check existing appointments, not booking this cycle: {e}", "error")
        if existing:
            if not search["config"].get("reschedule"):
                _finish_with_appointment(search, attempt, existing, entries, "Appointment already exists")
                return
            if _already_good(search, existing, found):
                _finish_with_appointment(search, attempt, existing, entries, "Existing appointment already fits")
                return
            if _reschedule(search, attempt, existing, found, entries, log):
                return
            # Leave the old appointment alone and try again next cycle
            found = None
            outcome = "booking_failed"
            picked = (day, start)

    if found:
        day, start = found
        log(f"Found slot: {_when(day, start)}, booking...")
        try:
            result = _create_fn({
                "date": day.isoformat(),
                "time": start,
                "type": search["appt_type"],
                "container": search["container_num"],
                "truckPlate": search["config"].get("truckPlate") or "",
            })
            appt_id = result.get("appointmentId")
            if appt_id:
                log(f"APPT CREATED: {appt_id}", "success")
                _db(lambda cur: _save_run(cur, search, attempt, "booked", found))
                _finish(
                    sid, "booked", entries,
                    ", appointment_id = %s, booked_date = %s, booked_time = %s, attempt_count = %s, last_run_at = now()",
                    (str(appt_id), _real_day(day, start), start, attempt),
                )
                return
            # No appointment in the answer does not mean none was made
            made = _existing_appointment(search, day)
            if made:
                _finish_with_appointment(search, attempt, made, entries, "APPT CREATED")
                return
            msgs = "; ".join(m.get("desc") or "" for m in result.get("messages", [])) or "no appointment returned"
            log(f"Booking failed: {msgs}", "error")
        except Exception as e:
            detail = str(e)
            response = getattr(e, "response", None)
            if response is not None:
                try:
                    user_msgs = response.json().get("responseBody", {}).get("UserMessages", [])
                    if user_msgs:
                        detail = user_msgs[0].get("MessageDescription", detail)
                except Exception:
                    pass
            log(f"Booking failed: {detail}", "error")
        outcome = "booking_failed" if found else outcome

    delay = _retry_delay(search, attempt)
    what = "No slot this cycle" if outcome == "no_slot" else "Not booked this cycle"
    log(f"{what}. Retry in {delay}s (attempt {attempt})", "retry")

    def save(cur):
        cur.execute(
            """
            UPDATE termpoint_autobook_searches
            SET attempt_count = %s, last_run_at = now(), next_run_at = now() + make_interval(secs => %s)
            WHERE id = %s
            """,
            (attempt, delay, sid),
        )
        _append_logs(cur, sid, entries)
        _save_run(cur, search, attempt, outcome, found or picked)

    _db(save)


def _due():
    def run(cur):
        cur.execute(
            "SELECT * FROM termpoint_autobook_searches WHERE status = 'searching' AND next_run_at <= now() ORDER BY next_run_at"
        )
        return cur.fetchall()

    return _db(run)


def _worker():
    print("[autobook] worker started", flush=True)
    while True:
        try:
            for search in _due():
                try:
                    run_cycle(search)
                except Exception:
                    print(f"[autobook] cycle failed for {search['id']}:\n{traceback.format_exc()}", flush=True)
        except Exception as e:
            print(f"[autobook] worker error: {e}", flush=True)
        time.sleep(POLL_SECONDS)


def start(slots_fn, create_fn, auth_rejected_fn=None, appointments_fn=None, manage_fn=None):
    """Start the worker with the server's own slot lookup, booking and appointment list."""
    global _slots_fn, _create_fn, _auth_rejected_fn, _appointments_fn
    _slots_fn, _create_fn, _auth_rejected_fn = slots_fn, create_fn, auth_rejected_fn
    _appointments_fn = appointments_fn
    global _manage_fn
    _manage_fn = manage_fn
    threading.Thread(target=_worker, name="autobook", daemon=True).start()
