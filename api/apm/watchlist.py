"""Container watchlist: ask the terminal about a set of containers on a schedule.

Tables are in api/dispatch_api/migrations/014_termpoint_watchlist.sql. A worker thread checks
every watched container, turns each difference from the previous answer into an event, and
delivers it. Every event shows on the page; email, text and the driver app are extra channels
a container can switch on.
"""

import datetime as dt
import os
import re
import smtplib
import threading
import time
import traceback
from email.message import EmailMessage

import alert_email
import graph_mail

from psycopg2.extras import Json

import autobook
import slot_history

CHECK_EVERY = int(os.getenv("WATCH_CHECK_SECONDS", "900"))
POLL_SECONDS = 30
DEAD_STATUSES = ("X", "R")
STATUS_NAMES = {"C": "Confirmed", "W": "Tentative", "P": "Pending", "R": "Rejected", "D": "Dispatched", "X": "Cancelled"}

_availability_fn = None
_gate_appointments_fn = None
_check_now = threading.Event()

_db = autobook._db


# ─── Channels ─────────────────────────────────────────────────────────────────

_email_status = {"at": 0, "ok": False, "note": ""}


def _email_ready():
    """Whether the mail account will actually accept a sign-in, rechecked every ten minutes."""
    if time.time() - _email_status["at"] < 600:
        return _email_status
    # Microsoft Graph when its app details are set; SMTP stays as the fallback.
    if graph_mail.configured():
        ok, note = graph_mail.check()
        _email_status.update(at=time.time(), ok=ok, note=note)
        return _email_status
    ok, note = False, "Email is not set up on the server yet."
    if os.getenv("SMTP_HOST") and os.getenv("SMTP_USER") and os.getenv("SMTP_PASS"):
        try:
            with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=15) as smtp:
                smtp.starttls()
                smtp.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"))
            ok, note = True, ""
        except smtplib.SMTPAuthenticationError as e:
            detail = str(e)
            note = ("The mail account refuses sign-in from the TMS: sending by app (SMTP AUTH) is switched off in Microsoft 365."
                    if "SmtpClientAuthentication is disabled" in detail else "The mail account rejected the saved password.")
        except Exception as e:
            note = f"The mail server could not be reached: {e}"[:200]
    _email_status.update(at=time.time(), ok=ok, note=note)
    return _email_status


def channels():
    """Which extra channels can deliver right now. The page is always on."""
    email = _email_ready()
    return {
        "page": True,
        "email": email["ok"],
        "emailNote": email["note"],
        "sms": False,   # needs a texting service
        "app": False,   # LASIE Dispatch push is not built yet
    }


def _send_email(to, subject, text, html=None, headers=None):
    if graph_mail.configured():
        graph_mail.send(to, subject, text, html, headers)
        return
    msg = EmailMessage()
    for k, v in (headers or {}).items():
        msg[k] = str(v)
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=20) as smtp:
        smtp.starttls()
        smtp.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"))
        smtp.send_message(msg)


TERMINAL = "APM Pier 400"


def _lfd_words(lfd):
    if not lfd:
        return None
    days = (lfd - autobook._today()).days
    when = ("today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days" if days > 1
            else f"passed {-days} day{'s' if days < -1 else ''} ago")
    return f"{lfd:%a %m/%d} ({when})"


def _details(watch, state):
    """Container facts for the alert email, from the watch row and the terminal's latest answer."""
    state = state or {}
    ready = state.get("ready")
    reasons = "; ".join(r for r in state.get("reasons") or [] if r)
    appt = state.get("appointment")
    appt_text = None
    if appt:
        appt_text = f"{_when(appt)} · {STATUS_NAMES.get(appt['status'], appt['status'])}"
        if appt.get("id"):
            appt_text += f" · #{appt['id']}"
        if appt.get("plate"):
            appt_text += f" · truck {appt['plate']}"
    return [
        ("Terminal", "APM Terminals Pier 400, Los Angeles (TERMPoint)"),
        ("Container", watch["container_num"]),
        ("Ready for appointment", {"YES": "Yes", "NO": "No"}.get(ready, ready or "Unknown")
                                  + (f" — {reasons}" if reasons and ready != "YES" else "")),
        ("Appointment", appt_text or "None booked"),
        ("Terminal warnings", "; ".join(appt.get("warnings") or []) if appt else None),
        ("Last free day", _lfd_words(watch.get("lfd")) or "Not entered"),
        ("Your note", watch.get("note")),
        ("Watching since", f"{watch['created_at']:%m/%d/%Y}" if watch.get("created_at") else None),
        ("Checked", alert_email.now_local().strftime("%m/%d %I:%M %p")),
    ]


def _deliver(watch, events, settings, state=None):
    """Send a container's new events on its extra channels. Returns what each channel did."""
    result = {}
    can = channels()
    if watch["notify_email"]:
        to = (settings or {}).get("email_to")
        if not can["email"]:
            result["email"] = "not set up"
        elif not to:
            result["email"] = "no address"
        else:
            try:
                subject, text, html, headers = alert_email.render(
                    terminal=TERMINAL, container=watch["container_num"], events=events,
                    details=_details(watch, state), page="/termpoint.html",
                    reason=f"Email is ticked for {watch['container_num']} on the APM (TERMPoint) watchlist",
                    refs=[e["id"] for e in events])
                _send_email(to, subject, text, html, headers)
                result["email"] = "sent"
            except Exception as e:
                result["email"] = f"failed: {e}"[:200]
    if watch["notify_sms"]:
        result["sms"] = "not set up"
    if watch["notify_app"]:
        result["app"] = "not set up"
    return result


# ─── Reading the terminal ─────────────────────────────────────────────────────

def _when(appt):
    return autobook._when(dt.date.fromisoformat(appt["date"]), (appt.get("slot") or "")[:5])


def _snapshots(containers):
    """What the terminal says now about each container: {container: state}."""
    ready = {}
    for c in _availability_fn({"containerNums": containers}).get("containers", []):
        num = (c.get("Container_Num") or "").strip().upper()
        ready[num] = {
            "ready": c.get("AppointmentReady"),
            "reasons": [r.get("GateApptErr_Dsc") if isinstance(r, dict) else str(r)
                        for r in c.get("ContainerAvailabilityReason") or []],
        }
    appts = {}
    for g in _gate_appointments_fn():
        num = (g.get("Container_Num") or "").strip().upper()
        if num not in containers or g.get("ApptStatus_Cd") in DEAD_STATUSES:
            continue
        appt = {
            "id": g.get("GateAppt_Id"),
            "date": (g.get("GateAppt_Dt") or "")[:10],
            "slot": g.get("Slot_Tm"),
            "status": g.get("ApptStatus_Cd"),
            "type": g.get("ApptType_Cd"),
            "plate": g.get("TruckPlate_Nbr"),
            # Routine reminders the terminal attaches to everything are not worth an alert
            "warnings": sorted(e.get("GateApptErr_Dsc") for e in g.get("GateAppointmentErr") or []
                               if e.get("GateApptErr_Dsc") and (e.get("ErrSeverity_Ind") or 0) >= 2),
        }
        # The soonest live appointment is the one that matters
        if num not in appts or (appt["date"], appt["slot"] or "") < (appts[num]["date"], appts[num]["slot"] or ""):
            appts[num] = appt
    return {c: {**ready.get(c, {"ready": None, "reasons": []}), "appointment": appts.get(c)} for c in containers}


def _events(container, old, new, lfd):
    """The differences between two answers, as (kind, level, message)."""
    out = []
    if old is None:
        return out  # first look is the baseline, not news
    if new["ready"] != old.get("ready"):
        if new["ready"] == "YES":
            out.append(("ready", "good", f"{container} is now ready for an appointment"))
        elif old.get("ready") == "YES":
            why = "; ".join(r for r in new["reasons"] if r)
            out.append(("not_ready", "attention", f"{container} is no longer ready for an appointment" + (f": {why}" if why else "")))
    a, b = old.get("appointment"), new["appointment"]
    if b and not a:
        out.append(("appt_new", "good", f"{container} has an appointment: {_when(b)} ({STATUS_NAMES.get(b['status'], b['status'])})"))
        for w in b["warnings"]:
            out.append(("warning_new", "attention", f"{container} terminal warning: {w}"))
    elif a and not b:
        out.append(("appt_gone", "attention", f"{container} no longer has an appointment (was {_when(a)}). It was cancelled or completed."))
    elif a and b:
        if (a["date"], a["slot"]) != (b["date"], b["slot"]):
            out.append(("appt_moved", "info", f"{container} appointment moved from {_when(a)} to {_when(b)}"))
        if a["status"] != b["status"]:
            level = "good" if b["status"] == "C" else "attention"
            out.append(("appt_status", level,
                        f"{container} appointment is now {STATUS_NAMES.get(b['status'], b['status'])} (was {STATUS_NAMES.get(a['status'], a['status'])})"))
        for w in b["warnings"]:
            if w not in a.get("warnings", []):
                out.append(("warning_new", "attention", f"{container} new terminal warning: {w}"))
        for w in a.get("warnings", []):
            if w not in b["warnings"]:
                out.append(("warning_cleared", "good", f"{container} warning cleared: {w}"))
    if lfd and not old.get("lfd_warned") and new.get("lfd_warned"):
        days = (lfd - autobook._today()).days
        when = "today" if days == 0 else "tomorrow" if days == 1 else f"passed on {lfd.strftime('%m/%d')}"
        out.append(("lfd_soon", "attention", f"{container} last free day is {when}"))
    return out


# ─── Appointments ─────────────────────────────────────────────────────────────
# Once a container is scheduled it leaves the watchlist, and its appointment is followed here.

def _appt_state(g):
    return {
        "date": (g.get("GateAppt_Dt") or "")[:10],
        "slot": g.get("Slot_Tm"),
        "status": g.get("ApptStatus_Cd"),
        "statusDesc": (g.get("ApptStatus_Dsc") or "").title(),
        "type": g.get("ApptType_Cd"),
        "warnings": sorted(e.get("GateApptErr_Dsc") for e in g.get("GateAppointmentErr") or []
                           if e.get("GateApptErr_Dsc") and (e.get("ErrSeverity_Ind") or 0) >= 2),
    }


def _status_name(state):
    return STATUS_NAMES.get(state.get("status")) or state.get("statusDesc") or state.get("status") or "unknown"


def _still_ahead(state):
    """Whether the appointment's slot has not started yet, in real calendar time."""
    try:
        gate_day = dt.date.fromisoformat(state["date"])
        start = (state.get("slot") or "")[:5]
        hour, minute = int(start[:2]), int(start[3:5])
        when = dt.datetime.combine(autobook._real_day(gate_day, start), dt.time(hour, minute), tzinfo=autobook.TERMINAL_TZ)
        return when > dt.datetime.now(autobook.TERMINAL_TZ)
    except Exception:
        return False


def _appt_events(container, appt_id, old, new):
    """Differences in one appointment between two checks, as (kind, level, message)."""
    label = f"{container} appointment #{appt_id}"
    out = []
    if new is None:
        # Past appointments simply age out of the terminal's list; only a future one going missing is news
        if old.get("status") not in DEAD_STATUSES and _still_ahead(old):
            out.append(("appt_gone", "attention", f"{label} ({_when(old)}) is no longer on the terminal's list. It may have been cancelled."))
        return out
    if old.get("status") != new["status"]:
        if new["status"] in DEAD_STATUSES:
            out.append(("appt_status", "attention", f"{label} ({_when(new)}) was {_status_name(new).lower()} by the terminal"))
        else:
            out.append(("appt_status", "good" if new["status"] == "C" else "info",
                        f"{label} is now {_status_name(new)} (was {_status_name(old)})"))
    if (old.get("date"), old.get("slot")) != (new["date"], new["slot"]):
        out.append(("appt_moved", "attention", f"{label} moved from {_when(old)} to {_when(new)}"))
    if new["status"] not in DEAD_STATUSES:
        for w in new["warnings"]:
            if w not in old.get("warnings", []):
                out.append(("warning_new", "attention", f"{label} new terminal warning: {w}"))
        for w in old.get("warnings", []):
            if w not in new["warnings"]:
                out.append(("warning_cleared", "good", f"{label} warning cleared: {w}"))
    return out


def check_appointments(gates=None):
    """Compare every listed appointment with what was last seen and record the changes."""
    if gates is None:
        gates = _gate_appointments_fn()
    current = {int(g["GateAppt_Id"]): (str(g.get("Container_Num") or "").strip().upper(), _appt_state(g))
               for g in gates if g.get("GateAppt_Id")}

    def run(cur):
        tenant = slot_history._tenant(cur)
        cur.execute("SELECT gate_appt_id, container_num, state FROM termpoint_appt_states WHERE tenant_id = %s", (tenant,))
        known = {r["gate_appt_id"]: r for r in cur.fetchall()}
        found = []
        for appt_id, (container, state) in current.items():
            if appt_id in known:
                found += [(container, e) for e in _appt_events(container, appt_id, known[appt_id]["state"], state)]
            cur.execute(
                """
                INSERT INTO termpoint_appt_states (tenant_id, gate_appt_id, container_num, state) VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id, gate_appt_id) DO UPDATE SET state = EXCLUDED.state, container_num = EXCLUDED.container_num, last_seen_at = now()
                """,
                (tenant, appt_id, container, Json(state)),
            )
        for appt_id, row in known.items():
            if appt_id not in current:
                found += [(row["container_num"], e) for e in _appt_events(row["container_num"], appt_id, row["state"], None)]
                cur.execute("DELETE FROM termpoint_appt_states WHERE tenant_id = %s AND gate_appt_id = %s", (tenant, appt_id))
        for container, (kind, level, message) in found:
            cur.execute(
                "INSERT INTO termpoint_watch_events (tenant_id, container_num, kind, level, message) VALUES (%s, %s, %s, %s, %s)",
                (tenant, container or "", kind, level, message),
            )
        return len(found)

    return _db(run)


def forget_appointments(appt_ids):
    """Called when the TMS itself changes an appointment, so that change is not reported back as news."""
    ids = [int(i) for i in appt_ids if i]
    if ids:
        try:
            _db(lambda cur: cur.execute("DELETE FROM termpoint_appt_states WHERE gate_appt_id = ANY(%s)", (ids,)))
        except Exception as e:
            print(f"[watchlist] could not reset appointment state: {e}", flush=True)


# ─── Worker ───────────────────────────────────────────────────────────────────

def check(watch_ids=None):
    """Check watched containers that are due (or the given ones) and record what changed."""
    def due(cur):
        if watch_ids:
            cur.execute("SELECT * FROM termpoint_watchlist WHERE id = ANY(%s::uuid[])", (list(watch_ids),))
        else:
            cur.execute(
                "SELECT * FROM termpoint_watchlist WHERE archived_at IS NULL AND (last_checked_at IS NULL OR last_checked_at <= now() - make_interval(secs => %s))",
                (CHECK_EVERY,),
            )
        return cur.fetchall()

    watches = _db(due)
    if not watches:
        return 0
    try:
        states = _snapshots([w["container_num"] for w in watches])
    except Exception as e:
        _db(lambda cur: cur.execute(
            "UPDATE termpoint_watchlist SET last_checked_at = now(), last_error = %s WHERE id = ANY(%s::uuid[])",
            (str(e)[:300], [str(w["id"]) for w in watches])))
        raise

    for w in watches:
        new = states[w["container_num"]]
        old = w["last_state"]
        new["lfd_warned"] = bool(w["lfd"] and (w["lfd"] - autobook._today()).days <= 1)
        found = _events(w["container_num"], old, new, w["lfd"])
        # The watchlist is for containers still waiting on an appointment. Once one is
        # scheduled the job is done, so the container comes off the list.
        scheduled = new["appointment"]
        if scheduled:
            if old is None:
                found.append(("removed", "info",
                              f"{w['container_num']} already has an appointment ({_when(scheduled)}, "
                              f"{STATUS_NAMES.get(scheduled['status'], scheduled['status'])}), so it was not kept on the watchlist"))
            else:
                found.append(("removed", "info", f"{w['container_num']} is scheduled, so it was taken off the watchlist"))

        def save(cur, w=w, new=new, found=found):
            events = []
            for kind, level, message in found:
                cur.execute(
                    """
                    INSERT INTO termpoint_watch_events (tenant_id, watch_id, container_num, kind, level, message)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, kind, level, message
                    """,
                    (w["tenant_id"], w["id"], w["container_num"], kind, level, message),
                )
                events.append(cur.fetchone())
            if new["appointment"]:
                # Set aside rather than deleted: the last free day typed in for it is still wanted
                cur.execute(
                    "UPDATE termpoint_watchlist SET archived_at = now(), last_state = %s, last_checked_at = now(), last_error = NULL WHERE id = %s",
                    (Json(new), w["id"]),
                )
            else:
                cur.execute(
                    """
                    UPDATE termpoint_watchlist
                    SET last_state = %s, last_checked_at = now(), last_error = NULL,
                        last_changed_at = CASE WHEN %s THEN now() ELSE last_changed_at END
                    WHERE id = %s
                    """,
                    (Json(new), bool(found), w["id"]),
                )
            cur.execute("SELECT * FROM termpoint_notify_settings WHERE tenant_id = %s", (w["tenant_id"],))
            return events, cur.fetchone()

        events, settings = _db(save)
        if events:
            delivery = _deliver(w, events, settings, new)
            if delivery:
                _db(lambda cur, events=events, delivery=delivery: cur.execute(
                    "UPDATE termpoint_watch_events SET delivery = %s WHERE id = ANY(%s::uuid[])",
                    (Json(delivery), [str(e["id"]) for e in events])))
    return len(watches)


def _worker():
    print(f"[watchlist] worker started, checking every {CHECK_EVERY}s", flush=True)
    last_appt_check = 0
    while True:
        try:
            check()
        except Exception:
            print(f"[watchlist] check failed:\n{traceback.format_exc()}", flush=True)
        if time.time() - last_appt_check >= CHECK_EVERY:
            last_appt_check = time.time()
            try:
                check_appointments()
            except Exception:
                print(f"[watchlist] appointment check failed:\n{traceback.format_exc()}", flush=True)
        _check_now.wait(POLL_SECONDS)
        _check_now.clear()


def start(availability_fn, gate_appointments_fn):
    global _availability_fn, _gate_appointments_fn
    _availability_fn, _gate_appointments_fn = availability_fn, gate_appointments_fn
    threading.Thread(target=_worker, name="watchlist", daemon=True).start()


# ─── API (called from the HTTP handler) ───────────────────────────────────────

def _iso(v):
    return v.isoformat() if v else None


def _public(w):
    state = w["last_state"] or {}
    return {
        "id": str(w["id"]),
        "container": w["container_num"],
        "note": w["note"],
        "lfd": _iso(w["lfd"]),
        "notifyEmail": w["notify_email"],
        "notifySms": w["notify_sms"],
        "notifyApp": w["notify_app"],
        "ready": state.get("ready"),
        "reasons": state.get("reasons") or [],
        "appointment": state.get("appointment"),
        "lastCheckedAt": _iso(w["last_checked_at"]),
        "lastChangedAt": _iso(w["last_changed_at"]),
        "lastError": w["last_error"],
        "createdAt": _iso(w["created_at"]),
    }


def list_all(_body=None):
    def run(cur):
        tenant = slot_history._tenant(cur)
        cur.execute("SELECT * FROM termpoint_watchlist WHERE tenant_id = %s AND archived_at IS NULL ORDER BY created_at", (tenant,))
        watches = [_public(w) for w in cur.fetchall()]
        # Last free days typed in for any container, watched now or not
        cur.execute("SELECT container_num, lfd FROM termpoint_watchlist WHERE tenant_id = %s AND lfd IS NOT NULL", (tenant,))
        lfds = {r["container_num"]: r["lfd"].isoformat() for r in cur.fetchall()}
        cur.execute(
            """
            SELECT id, container_num, kind, level, message, delivery, seen_at, created_at
            FROM termpoint_watch_events WHERE tenant_id = %s ORDER BY created_at DESC LIMIT 100
            """,
            (tenant,),
        )
        events = [{
            "id": str(e["id"]), "container": e["container_num"], "kind": e["kind"], "level": e["level"],
            "message": e["message"], "delivery": e["delivery"], "seen": e["seen_at"] is not None,
            "createdAt": _iso(e["created_at"]),
        } for e in cur.fetchall()]
        cur.execute("SELECT email_to, sms_to FROM termpoint_notify_settings WHERE tenant_id = %s", (tenant,))
        s = cur.fetchone() or {}
        return watches, events, s, lfds

    watches, events, s, lfds = _db(run)
    return {
        "watches": watches,
        "lfds": lfds,
        "events": events,
        "unseen": sum(1 for e in events if not e["seen"]),
        "settings": {"emailTo": s.get("email_to") or "", "smsTo": s.get("sms_to") or ""},
        "channels": channels(),
        "checkEverySeconds": CHECK_EVERY,
    }


def _container_list(value):
    nums = [re.sub(r"[^A-Z0-9]", "", c.upper()) for c in re.split(r"[\s,;]+", str(value or ""))]
    return [c for c in dict.fromkeys(nums) if c]


def _date(value):
    return dt.date.fromisoformat(value) if value else None


def add(body):
    containers = _container_list(body.get("containers") or body.get("container"))
    if not containers:
        raise Exception("Enter at least one container number")

    def run(cur):
        tenant = slot_history._tenant(cur)
        for c in containers:
            cur.execute(
                """
                INSERT INTO termpoint_watchlist (tenant_id, container_num, note, lfd, notify_email, notify_sms, notify_app)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, container_num) DO UPDATE
                    SET lfd = COALESCE(EXCLUDED.lfd, termpoint_watchlist.lfd),
                        -- a container put back on the list starts over with a fresh first look
                        last_state = CASE WHEN termpoint_watchlist.archived_at IS NULL THEN termpoint_watchlist.last_state END,
                        last_checked_at = CASE WHEN termpoint_watchlist.archived_at IS NULL THEN termpoint_watchlist.last_checked_at END,
                        archived_at = NULL
                """,
                (tenant, c, body.get("note") or None, _date(body.get("lfd")),
                 bool(body.get("notifyEmail")), bool(body.get("notifySms")), bool(body.get("notifyApp"))),
            )

    _db(run)
    _check_now.set()  # first look happens straight away
    return list_all()


def update(body):
    fields = {"note": "note", "lfd": "lfd", "notifyEmail": "notify_email", "notifySms": "notify_sms", "notifyApp": "notify_app"}
    sets, args = [], []
    for key, column in fields.items():
        if key in body:
            value = body[key]
            if key == "lfd":
                value = _date(value)
            elif key == "note":
                value = value or None
            else:
                value = bool(value)
            sets.append(f"{column} = %s")
            args.append(value)
    if sets:
        _db(lambda cur: cur.execute(f"UPDATE termpoint_watchlist SET {', '.join(sets)} WHERE id = %s", (*args, body.get("id"))))
    return list_all()


def set_lfd(body):
    """Record the last free day of any container, on the watchlist or not."""
    containers = _container_list(body.get("container"))
    if len(containers) != 1:
        raise Exception("One container number is required")
    lfd = _date(body.get("lfd"))

    def run(cur):
        cur.execute(
            """
            INSERT INTO termpoint_watchlist (tenant_id, container_num, lfd, archived_at) VALUES (%s, %s, %s, now())
            ON CONFLICT (tenant_id, container_num) DO UPDATE SET lfd = EXCLUDED.lfd
            """,
            (slot_history._tenant(cur), containers[0], lfd),
        )

    _db(run)
    return list_all()


def remove(body):
    _db(lambda cur: cur.execute("DELETE FROM termpoint_watchlist WHERE id = %s", (body.get("id"),)))
    return list_all()


def check_now(body):
    check([body["id"]] if body.get("id") else [w["id"] for w in list_all()["watches"]])
    return list_all()


def mark_seen(body):
    def run(cur):
        if body.get("ids"):
            cur.execute("UPDATE termpoint_watch_events SET seen_at = now() WHERE id = ANY(%s::uuid[]) AND seen_at IS NULL", (list(body["ids"]),))
        else:
            cur.execute("UPDATE termpoint_watch_events SET seen_at = now() WHERE tenant_id = %s AND seen_at IS NULL", (slot_history._tenant(cur),))

    _db(run)
    return list_all()


def save_settings(body):
    email_to = (body.get("emailTo") or "").strip() or None
    sms_to = (body.get("smsTo") or "").strip() or None
    if email_to and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_to):
        raise Exception("That does not look like an email address")

    def run(cur):
        cur.execute(
            """
            INSERT INTO termpoint_notify_settings (tenant_id, email_to, sms_to) VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id) DO UPDATE SET email_to = EXCLUDED.email_to, sms_to = EXCLUDED.sms_to, updated_at = now()
            """,
            (slot_history._tenant(cur), email_to, sms_to),
        )

    _db(run)
    return list_all()


def test_email(_body=None):
    """Send one test message to the saved address, so the dispatcher can see email works."""
    to = list_all()["settings"]["emailTo"]
    if not to:
        raise Exception("Save an email address first")
    if not channels()["email"]:
        raise Exception("Email is not set up on the server")
    sample = {"ready": "YES", "reasons": [], "appointment": None}
    watch = {"container_num": "TEST1234567", "lfd": autobook._today() + dt.timedelta(days=3),
             "note": "Sample container for the test email", "created_at": alert_email.now_local()}
    subject, text, html, headers = alert_email.render(
        terminal=TERMINAL, container="TEST1234567",
        events=[{"kind": "ready", "level": "good", "message": "TEST1234567 is now ready for an appointment"}],
        details=_details(watch, sample), page="/termpoint.html",
        reason="someone pressed Send test under Notification settings on the TERMPoint page",
        note="This is a test. Real alerts look exactly like this, with the real container's details.")
    _send_email(to, "[TEST] " + subject, text, html, headers)
    return {"sent": True, "to": to}
