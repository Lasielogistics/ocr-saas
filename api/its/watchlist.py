"""Container watchlist: ask ITS about a set of import containers on a schedule.

Tables are in api/dispatch_api/migrations/018_its_watchlist.sql. A worker thread asks about
every watched container that has not been delivered, turns each difference from the previous
answer into an event, shows it on the page and emails it when the container has email on.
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

import client
import db

# ITS repeats a 429 for the same question inside ten minutes, so never poll faster than 15.
CHECK_EVERY = max(900, int(os.getenv("ITS_WATCH_SECONDS", "900")))
HOLDS = (("Customs", "Customs"), ("Freight", "Freight"), ("Exam", "Exam"), ("Spot", "Spot"), ("Special", "Special"),
         ("LineFee", "Line fee"), ("PierPass", "PierPass/TMF"), ("PortFee", "Port fee"))
SPOT_PROBLEMS = ("UNABLE TO LOCATE", "AREA CLOSED")
# Spot notes that only say the container has not reached the yard yet
SPOT_IN_TRANSIT = ("ARRIVING", "SPOTTING")
CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{6,7}$")

_check_now = threading.Event()
_last_run = {"at": None, "error": None, "cached": False, "sentAt": None}


# ─── Email ────────────────────────────────────────────────────────────────────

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
            note = ("The mail account refuses sign-in from the TMS: sending by app (SMTP AUTH) is switched off in Microsoft 365."
                    if "SmtpClientAuthentication is disabled" in str(e) else "The mail account rejected the saved password.")
        except Exception as e:
            note = f"The mail server could not be reached: {e}"[:200]
    _email_status.update(at=time.time(), ok=ok, note=note)
    return _email_status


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


STATUS_WORDS = {"available": "Available for pickup", "delivered": "Delivered", "arriving": "Not yet discharged",
                "hold": "On hold", "not_available": "Not available", "unknown": "Unknown"}


def _details(watch, state):
    """Container facts for the alert email, from the latest ITS answer."""
    d = describe(state)
    today = db.now_local().date()

    def day(iso):
        if not iso:
            return None
        day_ = dt.date.fromisoformat(str(iso)[:10])
        gap = (day_ - today).days
        when = ("today" if gap == 0 else "tomorrow" if gap == 1 else f"in {gap} days" if gap > 1
                else f"passed {-gap} day{'s' if gap < -1 else ''} ago")
        return f"{day_:%a %m/%d} ({when})"

    def stamp(iso):
        return dt.datetime.fromisoformat(iso).astimezone(alert_email.LOCAL_TZ).strftime("%m/%d %I:%M %p") if iso else None

    holds = "; ".join(h["name"] + (f" ({h['note']})" if h["note"] and h["note"] != "OK" else "") for h in d["holds"])
    money = lambda v: f"${v:,.2f}" if v else None
    vessel = " / ".join(x for x in (d["vessel"], d["voyage"]) if x)
    return [
        ("Terminal", "ITS (International Transportation Service), Long Beach"),
        ("Container", watch["container_num"]),
        ("Status", STATUS_WORDS.get(d["status"], d["status"])),
        ("Spot", " — ".join(str(x) for x in (d["spot"], d["spotNote"]) if x and x != "OK")),
        ("Holds", holds or "None"),
        ("Last free day", day(d["lastFreeDay"])),
        ("Dwell-fee last free day", day(d["dwellLastFreeDay"])),
        ("Demurrage owed", money(d["demurrage"])),
        ("Demurrage paid through", day(d["demurragePaidThru"])),
        ("Dwell fee", money(d["dwellFee"])),
        ("Exam fee", money(d["examFee"])),
        ("Shipping line", d["line"]),
        ("Size/type", d["size"]),
        ("Vessel / voyage", vessel),
        ("B/L", d["bl"]),
        ("Trucking company", d["trucker"]),
        ("Discharged", stamp(d["dischargedAt"])),
        ("First available", stamp(d["firstAvailableAt"])),
        ("Delivered", stamp(d["deliveredAt"])),
        ("Your note", watch.get("note")),
        ("Checked", alert_email.now_local().strftime("%m/%d %I:%M %p")),
    ]


def _deliver(watch, events, email_to, state=None):
    """Email a container's new events. Returns what the channel did."""
    if not watch["notify_email"]:
        return {}
    if client.MOCK:
        return {"email": "not sent (mock data)"}
    if not _email_ready()["ok"]:
        return {"email": "not set up"}
    if not email_to:
        return {"email": "no address"}
    try:
        container = watch["container_num"]
        subject, text, html, headers = alert_email.render(
            terminal="ITS", container=container, events=events,
            details=_details(watch, state), page="/its.html",
            reason=f"Email is ticked for {container} on the ITS watchlist")
        _send_email(email_to, subject, text, html, headers)
        return {"email": "sent"}
    except Exception as e:
        return {"email": f"failed: {e}"[:200]}


# ─── Reading an ITS answer ────────────────────────────────────────────────────

def _field(state, name):
    """A field of an ITS container entry, whatever the capitalisation."""
    if name in state:
        return state[name]
    lowered = name.lower()
    for key, value in state.items():
        if key.lower() == lowered:
            return value
    return None


def _holds(state):
    """Holds on the container: {'Customs': 'CUSTOMS HOLD', ...}. In-transit spot notes are not holds."""
    found = {}
    for key, label in HOLDS:
        if _field(state, f"is{key}StatusOK") is False:
            note = str(_field(state, f"{key}StatusNote") or "").strip()
            if key == "Spot" and note.upper() in SPOT_IN_TRANSIT:
                continue
            found[label] = note
    return found


def _is_delivered(state):
    return str(_field(state, "spotNum") or "").upper() == "DELIVERED" or bool(_field(state, "deliveredDtTm"))


def _money(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _spot_problem(state):
    note = str(_field(state, "spotStatusNote") or "").upper()
    return next((p for p in SPOT_PROBLEMS if p in note), None)


def _day_words(day, today):
    gap = (day - today).days
    when = "is today" if gap == 0 else "is tomorrow" if gap == 1 else f"passed {-gap} day{'s' if gap < -1 else ''} ago"
    return f"{when} ({day:%m/%d})"


def _events(old, new, alerted, today):
    """What changed between two ITS answers for one container. Returns (events, alerted)."""
    events, alerted = [], dict(alerted or {})
    add = lambda kind, level, message: events.append({"kind": kind, "level": level, "message": message})

    if _is_delivered(new):
        if old is None or not _is_delivered(old):
            at = db.parse_dt(_field(new, "deliveredDtTm"))
            add("delivered", "good", "Delivered" + (f" {at:%m/%d %H:%M}" if at else ""))
        return events, alerted

    old_holds, new_holds = (_holds(old) if old else {}), _holds(new)
    for label, note in new_holds.items():
        if label == "Spot" and _spot_problem(new):
            continue  # reported below in its own words
        if label not in old_holds:
            add("hold_added", "attention", f"{label} hold" + (f": {note}" if note and note != "OK" else ""))
    for label in old_holds:
        if label not in new_holds:
            add("hold_released", "good", f"{label} hold released")

    problem = _spot_problem(new)
    if problem and (old is None or _spot_problem(old) != problem):
        add("spot_problem", "attention", f"Terminal reports {problem}")

    available, was = bool(_field(new, "isContainerAvailable")), bool(_field(old, "isContainerAvailable")) if old else None
    if available and not was:
        add("available", "good", f"Available for pickup, spot {_field(new, 'spotNum') or 'unknown'}")
    elif was and not available:
        add("unavailable", "attention", "No longer available" + (": " + ", ".join(new_holds) if new_holds else ""))

    for key, field, kind, label in (("lfd", "lastFreeDay", "lfd_soon", "Last free day"),
                                    ("dwell", "dwellFeeLFD", "dwell_lfd_soon", "Dwell-fee last free day")):
        day = db.parse_date(_field(new, field))
        if day and (day - today).days <= 1 and alerted.get(key) != day.isoformat():
            add(kind, "attention", f"{label} {_day_words(day, today)}")
            alerted[key] = day.isoformat()

    owed = _money(_field(new, "demurrageAmt"))
    if owed > 0 and owed != (_money(_field(old, "demurrageAmt")) if old else 0):
        add("demurrage", "attention", f"Demurrage owed: ${owed:,.2f}")
    return events, alerted


# ─── Checking ─────────────────────────────────────────────────────────────────

def check(watch_ids=None):
    """Ask ITS about the watched containers and record what changed."""
    def load(cur):
        sql = "SELECT * FROM its_watchlist WHERE tenant_id = %s"
        args = [db.tenant(cur)]
        if watch_ids:
            sql += " AND id = ANY(%s::uuid[])"
            args.append(list(watch_ids))
        else:
            sql += " AND delivered_at IS NULL"
        cur.execute(sql + " ORDER BY container_num", args)
        watches = cur.fetchall()
        cur.execute("SELECT email_to FROM its_notify_settings WHERE tenant_id = %s", (db.tenant(cur),))
        settings = cur.fetchone()
        return watches, (settings or {}).get("email_to")

    watches, email_to = db.run(load)
    _last_run.update(at=dt.datetime.now(dt.timezone.utc), error=None, cached=False, sentAt=None)
    if not watches:
        return {"checked": 0, "events": 0}
    try:
        answer = client.container_availability([w["container_num"] for w in watches])
    except client.ItsError as e:
        _last_run["error"] = str(e)
        raise
    _last_run.update(cached=answer["cached"], sentAt=answer["sentAt"])
    by_number = {str(_field(c, "containerNumber") or "").upper(): c for c in answer["containers"]}
    today = db.now_local().date()
    total = 0

    for watch in watches:
        new = by_number.get(watch["container_num"])
        if new is None:
            db.run(lambda cur: cur.execute(
                "UPDATE its_watchlist SET last_checked_at = now(), last_error = %s WHERE id = %s",
                ("ITS has no record of this container", watch["id"])))
            continue
        # A state recorded from mocked responses says nothing about the real container
        same_source = watch["mock"] == client.MOCK
        old = watch["last_state"] if same_source else None
        events, alerted = _events(old, new, watch["alerted"] if same_source else {}, today)
        delivery = _deliver(watch, events, email_to, new) if events else {}
        total += len(events)

        def save(cur):
            for e in events:
                cur.execute(
                    """INSERT INTO its_watch_events (tenant_id, watch_id, container_num, kind, level, message, delivery, mock)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (watch["tenant_id"], watch["id"], watch["container_num"], e["kind"], e["level"], e["message"],
                     Json(delivery), client.MOCK))
            cur.execute(
                """UPDATE its_watchlist SET last_state = %s, mock = %s, alerted = %s, last_checked_at = now(), last_error = NULL,
                          last_changed_at = CASE WHEN %s THEN now() ELSE last_changed_at END,
                          delivered_at = CASE WHEN %s THEN COALESCE(delivered_at, %s, now()) ELSE NULL END
                   WHERE id = %s""",
                (Json(new), client.MOCK, Json(alerted), bool(events) or old != new,
                 _is_delivered(new), db.parse_dt(_field(new, "deliveredDtTm")), watch["id"]))

        db.run(save)
    return {"checked": len(watches), "events": total, "cached": answer["cached"], "sentAt": answer["sentAt"]}


def _worker():
    print(f"[its watchlist] worker started, checking every {CHECK_EVERY}s", flush=True)
    next_at = 0
    while True:
        asked = _check_now.is_set()
        _check_now.clear()
        if asked or time.time() >= next_at:
            next_at = time.time() + CHECK_EVERY
            try:
                check()
            except client.ItsError as e:
                print(f"[its watchlist] check skipped: {e}", flush=True)
            except Exception:
                print(f"[its watchlist] check failed:\n{traceback.format_exc()}", flush=True)
        _check_now.wait(30)


def start():
    threading.Thread(target=_worker, name="its-watchlist", daemon=True).start()


# ─── API (called from the HTTP handler) ───────────────────────────────────────

def _status(state):
    if not state:
        return "unknown"
    if _is_delivered(state):
        return "delivered"
    if _field(state, "isContainerAvailable"):
        return "available"
    if str(_field(state, "spotNum") or "").upper() in SPOT_IN_TRANSIT:
        return "arriving"
    return "hold" if _holds(state) else "not_available"


def describe(state):
    """An ITS container entry in the words the TMS uses. Safe on None."""
    state = state or {}
    day = lambda name: db.iso(db.parse_date(_field(state, name)))
    when = lambda name: db.iso(db.parse_dt(_field(state, name)))
    return {
        "status": _status(state),
        "available": bool(_field(state, "isContainerAvailable")),
        "accessible": bool(_field(state, "isContainerAccessible")),
        "spot": _field(state, "spotNum"),
        "spotNote": _field(state, "spotStatusNote"),
        "holds": [{"name": name, "note": note} for name, note in _holds(state).items()],
        "lastFreeDay": day("lastFreeDay"),
        "dwellLastFreeDay": day("dwellFeeLFD"),
        "demurrage": _money(_field(state, "demurrageAmt")),
        "demurragePaidThru": day("demurrageLastPTD"),
        "demurrageGuaranteeThru": day("demurrageGTD"),
        "examFee": _money(_field(state, "examFeeAmt")),
        "dwellFee": _money(_field(state, "dwellFeeAmt")),
        "line": _field(state, "shippingLineScac"),
        "size": _field(state, "containerSzTpHt"),
        "chassis": _field(state, "chassisNumber"),
        "bl": _field(state, "blNum"),
        "vessel": _field(state, "vesselName"),
        "voyage": _field(state, "voyageNum"),
        "trucker": _field(state, "truckingCoName"),
        "deliveryOrderRemark": _field(state, "deliveryOrderRemark"),
        "estDischarge": _field(state, "estDischargeDateShift"),
        "firstAvailableAt": when("firstAvailableDtTm"),
        "firstDeliverableAt": when("firstDeliverableDtTm"),
        "dischargedAt": when("dischargedDtTm"),
        "deliveredAt": when("deliveredDtTm"),
    }


def _public(w):
    known = w["last_state"] if w["mock"] == client.MOCK else None
    return {
        "id": str(w["id"]),
        "container": w["container_num"],
        "note": w["note"] or "",
        "notifyEmail": w["notify_email"],
        "watched": True,
        "checked": known is not None,
        "mock": w["mock"],
        "lastCheckedAt": db.iso(w["last_checked_at"]),
        "lastChangedAt": db.iso(w["last_changed_at"]),
        "error": w["last_error"],
        "createdAt": db.iso(w["created_at"]),
        **describe(known),
    }


def _public_event(e):
    return {"id": str(e["id"]), "container": e["container_num"], "kind": e["kind"], "level": e["level"],
            "message": e["message"], "delivery": e["delivery"], "seen": e["seen_at"] is not None, "at": db.iso(e["created_at"])}


def _containers(value):
    if isinstance(value, str):
        value = re.split(r"[\s,;]+", value)
    return [c for c in dict.fromkeys(str(v).strip().upper() for v in (value or [])) if c]


def list_all(_body=None):
    def load(cur):
        tenant = db.tenant(cur)
        cur.execute("SELECT * FROM its_watchlist WHERE tenant_id = %s ORDER BY delivered_at IS NOT NULL, created_at DESC", (tenant,))
        watches = cur.fetchall()
        cur.execute("SELECT * FROM its_watch_events WHERE tenant_id = %s AND mock = %s ORDER BY created_at DESC LIMIT 200",
                    (tenant, client.MOCK))
        events = cur.fetchall()
        cur.execute("SELECT email_to FROM its_notify_settings WHERE tenant_id = %s", (tenant,))
        return watches, events, cur.fetchone()

    watches, events, settings = db.run(load)
    email = _email_ready()
    return {
        "watches": [_public(w) for w in watches],
        "events": [_public_event(e) for e in events],
        "unseen": sum(1 for e in events if e["seen_at"] is None),
        "settings": {"emailTo": (settings or {}).get("email_to") or ""},
        "channels": {"page": True, "email": email["ok"], "emailNote": email["note"]},
        "checkEverySeconds": CHECK_EVERY,
        "lastRun": {"at": db.iso(_last_run["at"]), "error": _last_run["error"],
                    "cached": _last_run["cached"], "sentAt": _last_run["sentAt"]},
    }


def add(body):
    containers = _containers(body.get("containers") or body.get("container"))
    if not containers:
        raise ValueError("Give at least one container number")
    bad = [c for c in containers if not CONTAINER_RE.match(c)]
    if bad:
        raise ValueError("Not a container number: " + ", ".join(bad))

    def save(cur):
        for container in containers:
            cur.execute(
                """INSERT INTO its_watchlist (tenant_id, container_num, note, notify_email) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (tenant_id, container_num) DO UPDATE
                   SET note = COALESCE(EXCLUDED.note, its_watchlist.note)""",
                (db.tenant(cur), container, (body.get("note") or "").strip() or None, body.get("notifyEmail", True)))

    db.run(save)
    _check_now.set()
    return {"added": containers}


def update(container, body):
    def save(cur):
        cur.execute(
            """UPDATE its_watchlist SET note = COALESCE(%s, note), notify_email = COALESCE(%s, notify_email)
               WHERE tenant_id = %s AND container_num = %s RETURNING *""",
            (body.get("note"), body.get("notifyEmail"), db.tenant(cur), container.upper()))
        return cur.fetchone()

    row = db.run(save)
    if not row:
        raise LookupError(f"{container.upper()} is not on the ITS watchlist")
    return _public(row)


def remove(container):
    def delete(cur):
        cur.execute("DELETE FROM its_watchlist WHERE tenant_id = %s AND container_num = %s", (db.tenant(cur), container.upper()))
        return cur.rowcount

    if not db.run(delete):
        raise LookupError(f"{container.upper()} is not on the ITS watchlist")
    return {"removed": container.upper()}


def check_now(_body=None):
    result = check()
    return {**result, **list_all()}


def mark_seen(body):
    ids = body.get("ids")

    def save(cur):
        if ids:
            cur.execute("UPDATE its_watch_events SET seen_at = now() WHERE tenant_id = %s AND id = ANY(%s::uuid[]) AND seen_at IS NULL",
                        (db.tenant(cur), list(ids)))
        else:
            cur.execute("UPDATE its_watch_events SET seen_at = now() WHERE tenant_id = %s AND seen_at IS NULL", (db.tenant(cur),))
        return cur.rowcount

    return {"seen": db.run(save)}


def save_settings(body):
    email_to = (body.get("emailTo") or "").strip() or None

    def save(cur):
        cur.execute(
            """INSERT INTO its_notify_settings (tenant_id, email_to) VALUES (%s, %s)
               ON CONFLICT (tenant_id) DO UPDATE SET email_to = EXCLUDED.email_to, updated_at = now()""",
            (db.tenant(cur), email_to))

    db.run(save)
    return {"settings": {"emailTo": email_to or ""}}


def container(number, refresh=False):
    """One container: the watchlist's last answer, or a lookup at ITS when it is not watched.

    This is the call for other parts of the TMS (the dispatch sheet). It costs ITS nothing for a
    watched container unless refresh is asked for, and a lookup is still subject to ITS's rule
    of one identical request per ten minutes.
    """
    number = number.strip().upper()
    if not CONTAINER_RE.match(number):
        raise ValueError(f"Not a container number: {number}")

    def load(cur):
        tenant = db.tenant(cur)
        cur.execute("SELECT * FROM its_watchlist WHERE tenant_id = %s AND container_num = %s", (tenant, number))
        watch = cur.fetchone()
        cur.execute("SELECT * FROM its_watch_events WHERE tenant_id = %s AND container_num = %s AND mock = %s "
                    "ORDER BY created_at DESC LIMIT 50", (tenant, number, client.MOCK))
        return watch, cur.fetchall()

    watch, events = db.run(load)
    if watch and refresh:
        check([str(watch["id"])])
        watch, events = db.run(load)
    if watch:
        return {**_public(watch), "events": [_public_event(e) for e in events]}

    answer = client.container_availability([number])
    if not answer["containers"]:
        raise LookupError(f"ITS has no record of {number}")
    return {"container": number, "watched": False, "checked": True, "mock": client.MOCK,
            "lastCheckedAt": answer["sentAt"], "events": [], **describe(answer["containers"][0])}
