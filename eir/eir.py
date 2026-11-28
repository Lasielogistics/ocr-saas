"""tms-eir: fetch equipment interchange receipts (gate tickets) for our containers.

Works a queue (eir_requests, migration 026). Requests come from:
  * a driver completing a stop at APM in the driver app - Postgres trigger (migration 027)
    queues the lookup and wakes us. THIS IS THE INTENDED WAY: one search per gate move.
  * the TMS (POST /eir/fetch, the EIR page and container details) - manual
  * ROUTINE CHECKS, a stopgap while drivers don't complete every APM stop in the app yet:
      scan_broker()   - broker sheet rows at APM with an actual out-gate / in-gate date
      scan_dispatch() - dispatch moves with a stop at APM
      nightly_sweep() - every container still out from APM: "anything at APM today?"
    Once the driver trigger covers all moves, set EIR_ROUTINE_CHECKS=0 and remove these.

Containers are reused: after the empty is returned the same number goes out again, often within
days, for someone else (or for us on a new load). So a container is searched only until its
ticket for that move is found (covered()), the sweep stops once the container is back, and a
ticket is only kept if it was our trucking company on it (EIR_OUR_TRUCKERS) and the right
container.
Idle it holds one DB connection (LISTEN eir) and uses no CPU; the browser only runs while
there are searches to do. One search at a time with a pause between, so APM's site and our
server both see very little load.

APM (eirinquiry.apmterminals.com) returns one ticket per search for a +-3 day window around
the date, and a blank page when the window holds none or several, so search dates are picked
so the window can only hold the ticket wanted (see migration 026 / probe_dates()).

Run: python eir.py            (service loop)
     python eir.py --once     (scan + work the queue once, then exit)
     python eir.py --queue    (work the queue once, no scanning)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import select
import sys
import time
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras

DB = os.getenv("DATABASE_URL", "postgresql://tms:tms_secret_password@tms-postgres:5432/tms_main")
BROKER_DB = os.getenv("BROKER_DATABASE_URL", DB.rsplit("/", 1)[0] + "/broker_sheets")
DOCS = Path(os.getenv("DOCS_DIR", "/docs"))
TENANT = os.getenv("EIR_TENANT_ID", "00000000-0000-0000-0000-000000000001")
TZ = ZoneInfo("America/Los_Angeles")
SCAN_EVERY_S = int(os.getenv("EIR_SCAN_EVERY_MIN", "30")) * 60
SWEEP_AT = os.getenv("EIR_SWEEP_AT", "23:30")          # local time, daily
LOOKBACK_DAYS = int(os.getenv("EIR_LOOKBACK_DAYS", "30"))
PAUSE_S = float(os.getenv("EIR_PAUSE_S", "2"))
MAX_PER_BATCH = int(os.getenv("EIR_MAX_PER_BATCH", "40"))
# Stopgap until the driver trigger (migration 027) covers every APM move; then set to 0 and remove.
ROUTINE_CHECKS = os.getenv("EIR_ROUTINE_CHECKS", "1") != "0"
# Our trucker code(s) on APM tickets. A ticket for anyone else is a reused container, not ours.
OUR_TRUCKERS = {c.strip().upper() for c in os.getenv("EIR_OUR_TRUCKERS", "LLOV").split(",") if c.strip()}

APM_URL = "https://eirinquiry.apmterminals.com/"
APM_LOCATION = "LSA"        # APM Terminals Los Angeles (Pier 400) on APM's EIR site
APM_NAMES = re.compile(r"^\s*(APM|APMT|APM\s*TERMINALS?|PIER\s*400)\b", re.I)
CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{6,7}$")


def log(*a):
    print(dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def today():
    return dt.datetime.now(TZ).date()


def parse_mdy(s):
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$", s or "")
    if not m:
        return None
    y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
    try:
        return dt.date(y, int(m[1]), int(m[2]))
    except ValueError:
        return None


# ── Queue ─────────────────────────────────────────────────────────────────────

def add_request(cur, container, kind, event_date, source, note=None, user=None):
    """Idempotent: one request per (container, kind, date)."""
    container = (container or "").strip().upper()
    if not CONTAINER_RE.match(container) or not event_date:
        return False
    cur.execute("""INSERT INTO eir_requests (tenant_id, container, kind, event_date, source, source_note, requested_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, terminal, container, kind, event_date) DO NOTHING""",
                (TENANT, container, kind, event_date, source, note, user))
    return cur.rowcount > 0


OUT_MOVES, IN_MOVES = ("load_out", "empty_out"), ("empty_in", "load_in")


def covered(cur, container, kind, d):
    """Why this search isn't needed any more, or None. Containers are reused, so once the ticket
    for a move is found we stop looking for that container around that date. Manual ('around')
    lookups always run: someone asked."""
    if kind == "out":
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = 'APM' AND move = ANY(%s)
                        AND arrived_at::date BETWEEN %s AND %s LIMIT 1""",
                    (container, list(OUT_MOVES), d - dt.timedelta(days=6), d + dt.timedelta(days=1)))
        r = cur.fetchone()
        return f"already have its out-gate ticket {r[0]}" if r else None
    if kind == "in":
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = 'APM' AND move = ANY(%s)
                        AND arrived_at::date BETWEEN %s AND %s LIMIT 1""",
                    (container, list(IN_MOVES), d - dt.timedelta(days=1), d + dt.timedelta(days=6)))
        r = cur.fetchone()
        return f"already have its in-gate ticket {r[0]}" if r else None
    if kind == "day":
        # Sweep / driver trigger: done once the container is back after its last out-gate.
        cur.execute("""SELECT move, ticket_no, arrived_at FROM eir_tickets WHERE container = %s AND terminal = 'APM'
                        AND arrived_at::date <= %s ORDER BY arrived_at DESC LIMIT 1""", (container, d))
        r = cur.fetchone()
        if r and r[0] in IN_MOVES:
            return f"container is back (in-gate ticket {r[1]} on {r[2]:%m/%d})"
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = 'APM'
                        AND arrived_at::date = %s LIMIT 1""", (container, d))
        r = cur.fetchone()
        return f"already have ticket {r[0]} for that day" if r else None
    return None


def probe_dates(kind, d):
    t = today()
    if kind == "out":
        dates = [d - dt.timedelta(days=3), d - dt.timedelta(days=2)]
    elif kind == "in":
        dates = [d + dt.timedelta(days=3), d + dt.timedelta(days=2)]
    elif kind == "day":
        dates = [d + dt.timedelta(days=3)]
    else:  # around
        dates = [d, d - dt.timedelta(days=3), d + dt.timedelta(days=3)]
    return dates


# ── Sources ───────────────────────────────────────────────────────────────────

def scan_broker(conn):
    """Broker sheet rows at APM: actual out-gate date -> 'out'; in-gate date returned to APM -> 'in'."""
    rows = broker_rows()
    if rows is None:
        return 0
    since = today() - dt.timedelta(days=LOOKBACK_DAYS)
    n = 0
    cur = conn.cursor()
    for d in rows:
        c = d.get("CONTAINER")
        if APM_NAMES.match(d.get("TERMINAL") or ""):
            og = parse_mdy(d.get("Actual Out-gate Date (In Yard)")) or parse_mdy(d.get("Out-gate Date"))
            if og and since <= og <= today() and parse_mdy(d.get("Actual Out-gate Date (In Yard)")):
                n += add_request(cur, c, "out", og, "broker", "broker sheet: actual out-gate date")
        ig = parse_mdy(d.get("In-gate date"))
        if ig and since <= ig <= today() and APM_NAMES.match(d.get("Return Location") or ""):
            n += add_request(cur, c, "in", ig, "broker", "broker sheet: in-gate date, returned to APM")
    conn.commit()
    return n


def scan_dispatch(conn):
    """Dispatch moves with a stop at APM (any move type: pre-pull, return, export...)."""
    cur = conn.cursor()
    cur.execute("""
        SELECT m.container_number, m.move_type, m.move_date, s.action, s.status, s.status_updated_at
          FROM moves m JOIN move_stops s ON s.move_id = m.id
         WHERE m.tenant_id = %s AND m.status <> 'canceled'
           AND s.location_name ~* '^\\s*(APM|APMT|APM\\s*TERMINALS?|PIER\\s*400)\\M'
           AND m.move_date >= %s""", (TENANT, today() - dt.timedelta(days=LOOKBACK_DAYS)))
    n = 0
    for cntr, mtype, mdate, action, sstatus, s_at in cur.fetchall():
        done = (sstatus or "").lower() in ("done", "completed", "complete")
        d = s_at.astimezone(TZ).date() if (done and s_at) else mdate
        if not d or d > today():
            continue
        a = (action or "").lower()
        kind = "out" if "out-gate" in a or "outgate" in a or "pick" in a else \
               "in" if "in-gate" in a or "ingate" in a or "return" in a or "drop empty" in a else "around"
        n += add_request(conn.cursor(), cntr, kind, d, "dispatch", f"dispatch {mtype}: {action}")
    conn.commit()
    return n


def broker_rows():
    try:
        bconn = psycopg2.connect(BROKER_DB)
    except Exception as e:
        log("broker sheet: can't reach broker_sheets:", str(e).splitlines()[0])
        return None
    try:
        bcur = bconn.cursor()
        bcur.execute("""SELECT r.data FROM sheet_rows r JOIN sheet_tabs t USING (gid)
                         WHERE t.title IN ('Daily report', 'Completed')""")
        return [r[0] for r in bcur.fetchall()]
    finally:
        bconn.close()


def returned_elsewhere(conn):
    """Containers whose empty went back somewhere (any terminal or yard) after their last APM
    out-gate, per the broker sheet or a completed dispatch return. The sweep skips them: the
    next APM ticket for that number would be someone else's reuse."""
    cur = conn.cursor()
    cur.execute("""SELECT container, max(arrived_at)::date FROM eir_tickets
                    WHERE terminal = 'APM' AND move = ANY(%s) GROUP BY 1""", (list(OUT_MOVES),))
    last_out = dict(cur.fetchall())
    back = set()
    for d in broker_rows() or []:
        c = (d.get("CONTAINER") or "").strip().upper()
        ig = parse_mdy(d.get("In-gate date"))
        if c in last_out and ig and ig >= last_out[c]:
            back.add(c)
    cur.execute("""SELECT upper(m.container_number), max(s.status_updated_at)
                     FROM moves m JOIN move_stops s ON s.move_id = m.id
                    WHERE m.tenant_id = %s AND s.status = 'done'
                      AND s.action ~* '(in-?gate|return|drop empty)' GROUP BY 1""", (TENANT,))
    for c, at in cur.fetchall():
        if c in last_out and at and at.astimezone(TZ).date() >= last_out[c]:
            back.add(c)
    return back


def nightly_sweep(conn):
    """'Anything at APM today?' for every container still out from APM (last load-out ticket
    has no later empty-in), plus today's broker/dispatch APM containers."""
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT o.container FROM eir_tickets o
         WHERE o.tenant_id = %s AND o.terminal = 'APM' AND o.move IN ('load_out', 'empty_out')
           AND o.departed_at >= now() - interval '45 days'
           AND NOT EXISTS (SELECT 1 FROM eir_tickets i WHERE i.container = o.container AND i.terminal = 'APM'
                            AND i.move IN ('empty_in', 'load_in') AND i.arrived_at > o.arrived_at)""", (TENANT,))
    conts = [r[0] for r in cur.fetchall()]
    back = returned_elsewhere(conn)
    conts = [c for c in conts if c not in back]
    n = sum(add_request(cur, c, "day", today(), "sweep", "nightly: anything at APM today?") for c in conts)
    conn.commit()
    return n


# ── APM site ──────────────────────────────────────────────────────────────────

FIELDS_JS = """() => {
  const out = {}, ids = {};
  for (const s of document.querySelectorAll('#RptView span[id^="fvTicket_"]')) {
    const v = s.innerText.replace(/\\s+/g, ' ').trim();
    ids[s.id.replace('fvTicket_', '')] = v;
    const td = s.closest('td');
    const lab = td && td.previousElementSibling ? td.previousElementSibling.innerText.replace(/\\s+/g, ' ').trim() : '';
    if (lab && lab.endsWith(':')) out[lab.slice(0, -1)] = ((out[lab.slice(0, -1)] || '') + ' ' + v).trim();
  }
  return {labels: out, ids};
}"""

MOVES = {"LOAD OUT": "load_out", "EMPTY IN": "empty_in", "LOAD IN": "load_in", "FULL IN": "load_in",
         "EMPTY OUT": "empty_out", "FULL OUT": "load_out"}


def apm_search(page, container, d):
    """Returns ('ticket', data) / ('blank', None)."""
    page.goto(APM_URL, wait_until="domcontentloaded", timeout=60000)
    page.select_option("#ddlLocation", APM_LOCATION)
    page.fill("#txtArrivalDate", d.strftime("%m/%d/%Y"))
    page.fill("#txtChassisOrContainer", container)
    # The search is a full form post; APM's bot check runs first, so the result page takes
    # ~20 s. Wait for that page to finish loading, then see whether it holds a ticket.
    with page.expect_navigation(wait_until="load", timeout=120000):
        page.click("#btnGenerate")
    try:
        page.wait_for_selector("#fvTicket_Label3", timeout=5000)
    except Exception:
        return "blank", None
    page.wait_for_timeout(500)
    f = page.evaluate(FIELDS_JS)
    ids, lab = f["ids"], f["labels"]

    def when(s):
        m = re.search(r"(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}):(\d{2})", s or "")
        if not m:
            return None
        day = parse_mdy(m[1])
        return dt.datetime(day.year, day.month, day.day, int(m[2]), int(m[3])) if day else None

    stamps = [ids.get("Label37") or "", ids.get("Label29") or ""]
    move_raw = re.sub(r"\s+", " ", ids.get("Label31", "")).strip()
    data = {
        "ticket_no": ids.get("Label3", "").strip(),
        "line_code": ids.get("Label5"), "line_name": ids.get("Label6"),
        # Time boxes are labelled in their text ("Arrive: ...", "Departed: ..."), and which box
        # holds which differs by move (an empty in has only "Arrive" in Label29).
        "arrived_at": when(next((v for v in stamps if v.lower().startswith("arriv")), None)),
        "departed_at": when(next((v for v in stamps if v.lower().startswith("depart")), None)),
        "move_raw": move_raw, "move": MOVES.get(move_raw.upper(), "other"),
        "trucker_code": ids.get("Label7"), "trucker_name": ids.get("Label9"),
        "driver_name": lab.get("Driver") or ids.get("Label8"),
        "container": (lab.get("Container") or ids.get("Label10") or "").replace(" ", "").upper(),
        "size": ids.get("Label24"), "type": ids.get("Label25"), "height": ids.get("Label26"),
        "chassis": lab.get("Chassis"), "chassis_size_type": lab.get("Chassis Size/Type"),
        "vessel": ids.get("Label12"), "voyage": ids.get("Label13"), "vessel_call": ids.get("Label14"),
        "port": ids.get("Label15"), "release_no": lab.get("Release"),
        "genset": lab.get("Gen Set"), "driver_id": lab.get("Driver ID") or ids.get("Label18"),
        "temp": lab.get("Temp"), "scale_wt": lab.get("Scale Wt"), "seals": lab.get("Seals"),
        "fields": {"labels": lab, "ids": ids},
    }
    data = {k: (v.strip() if isinstance(v, str) else v) or (None if isinstance(v, str) else v) for k, v in data.items()}
    return "ticket", data


def save_files(page, data, d, container):
    """PNG + PDF + HTML of the ticket on screen. Only called once the ticket is accepted as ours."""
    rel = f"{TENANT}/eir/APM/{(data['arrived_at'] or dt.datetime.combine(d, dt.time())).strftime('%Y/%m')}"
    base = f"{(data['arrived_at'] or d).strftime('%Y-%m-%d')}_{data['container'] or container}_{data['move']}_{data['ticket_no']}"
    (DOCS / rel).mkdir(parents=True, exist_ok=True)
    page.locator("#RptView").screenshot(path=str(DOCS / rel / f"{base}.png"))
    page.pdf(path=str(DOCS / rel / f"{base}.pdf"), format="Letter", print_background=True)
    (DOCS / rel / f"{base}.html").write_text(page.locator("#RptView").evaluate("e => e.outerHTML"))
    data.update(pdf_path=f"{rel}/{base}.pdf", png_path=f"{rel}/{base}.png", html_path=f"{rel}/{base}.html")


def save_ticket(cur, data, searched):
    cols = ["ticket_no", "move_raw", "move", "container", "size", "type", "height", "chassis", "chassis_size_type",
            "line_code", "line_name", "trucker_code", "trucker_name", "arrived_at", "departed_at", "vessel", "voyage",
            "vessel_call", "port", "release_no", "genset", "driver_id", "driver_name", "temp", "scale_wt", "seals",
            "pdf_path", "png_path", "html_path"]
    vals = [data.get(c) for c in cols]
    cur.execute(f"""
        INSERT INTO eir_tickets (tenant_id, terminal, location, {', '.join(cols)}, fields, searched_date)
        VALUES (%s, 'APM', %s, {', '.join(['%s'] * len(cols))}, %s, %s)
        ON CONFLICT (terminal, location, ticket_no) DO UPDATE SET
            {', '.join(f'{c} = EXCLUDED.{c}' for c in cols if c != 'ticket_no')},
            fields = EXCLUDED.fields, fetched_at = now()
        RETURNING id, (xmax = 0)""",
                [TENANT, APM_LOCATION, *vals, psycopg2.extras.Json(data["fields"]), searched])
    return cur.fetchone()


# ── Worker ────────────────────────────────────────────────────────────────────

def due_requests(conn, limit):
    cur = conn.cursor()
    cur.execute("""SELECT id, container, kind, event_date, attempts, source FROM eir_requests
                    WHERE status = 'pending' AND next_try_at <= now() AND terminal = 'APM'
                    ORDER BY (source = 'manual') DESC, next_try_at, id LIMIT %s""", (limit,))
    rows = cur.fetchall()
    conn.commit()   # end the transaction: otherwise now() stays frozen and retries never come due
    return rows


def work_queue(conn):
    reqs = due_requests(conn, MAX_PER_BATCH)
    if not reqs:
        return 0
    from playwright.sync_api import sync_playwright
    done = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
        try:
            ctx = browser.new_context(viewport={"width": 1000, "height": 900}, locale="en-US", timezone_id="America/Los_Angeles")
            page = ctx.new_page()
            back = returned_elsewhere(conn) if any(r[5] == "sweep" for r in reqs) else set()
            for rid, container, kind, d, attempts, source in reqs:
                cur = conn.cursor()
                why = covered(cur, container, kind, d)
                if not why and source == "sweep" and container in back:
                    why = "container was returned (broker sheet / dispatch) after its last APM out-gate"
                if why:
                    cur.execute("""UPDATE eir_requests SET status = 'skipped', last_error = %s, done_at = now()
                                   WHERE id = %s""", (why, rid))
                    conn.commit()
                    log(f"{container} {kind} {d}: not searching, {why}")
                    continue
                found, err, other = [], None, None
                for sd in probe_dates(kind, d):
                    t0 = time.time()
                    try:
                        result, data = apm_search(page, container, sd)
                    except Exception as e:
                        result, data, err = "error", None, f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
                    tid = None
                    if result == "ticket":
                        who = (data.get("trucker_code") or "").upper()
                        if data["container"] and data["container"] != container:
                            result, err = "error", f"site returned {data['container']} for {container}"
                        elif OUR_TRUCKERS and who not in OUR_TRUCKERS:
                            # Reused container: this move was another company's. Don't keep it.
                            result = "not_ours"
                            err = (f"ticket {data['ticket_no']} ({data['move_raw']} {data['arrived_at'] or ''}) "
                                   f"was {data.get('trucker_name') or who or 'another trucker'}, not us")
                            log(f"{container} {kind} {d}: {err}")
                        else:
                            save_files(page, data, sd, container)
                            tid, new = save_ticket(cur, data, sd)
                            found.append(tid)
                            log(f"{container} {kind} {d}: ticket {data['ticket_no']} {data['move_raw']} "
                                f"{data['arrived_at']} ({'new' if new else 'already saved'}) via {sd}")
                    cur.execute("""INSERT INTO eir_searches (request_id, terminal, location, container, search_date, result,
                                                             ticket_id, error, duration_ms)
                                   VALUES (%s, 'APM', %s, %s, %s, %s, %s, %s, %s)""",
                                (rid, APM_LOCATION, container, sd, result, tid, err if result in ("error", "not_ours") else None,
                                 int((time.time() - t0) * 1000)))
                    conn.commit()
                    time.sleep(PAUSE_S)
                    if result == "not_ours":
                        other = err
                        err = None
                    if found and kind != "around":
                        break
                if found:
                    cur.execute("""UPDATE eir_requests SET status = 'found', attempts = attempts + 1, ticket_ids = %s,
                                   last_error = NULL, done_at = now() WHERE id = %s""", (found, rid))
                elif err and attempts < 4:
                    cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                                   next_try_at = now() + interval '1 hour' WHERE id = %s""", (err, rid))
                elif d >= today() - dt.timedelta(days=1) and attempts < 4:
                    # Recent: the ticket may not be posted yet, or a second move may land in the window.
                    cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                                   next_try_at = now() + interval '3 hours' WHERE id = %s""",
                                ("nothing found yet; trying again later", rid))
                else:
                    cur.execute("""UPDATE eir_requests SET status = %s, attempts = attempts + 1, last_error = %s,
                                   done_at = now() WHERE id = %s""",
                                ("error" if err else "none",
                                 err or other or "APM shows no single ticket for these dates", rid))
                    if not err:
                        log(f"{container} {kind} {d}: nothing found")
                conn.commit()
                done += 1
        finally:
            browser.close()
    return done


def scan_all(conn):
    a = scan_broker(conn)
    b = scan_dispatch(conn)
    if a or b:
        log(f"scan: {a} new from broker sheet, {b} new from dispatch")


def loop():
    if ROUTINE_CHECKS:
        log(f"tms-eir: driver trigger + manual; routine checks ON (scan every {SCAN_EVERY_S // 60} min, "
            f"sweep at {SWEEP_AT}, lookback {LOOKBACK_DAYS} days)")
    else:
        log("tms-eir: driver trigger + manual only (routine checks off)")
    last_scan, last_sweep_day = 0.0, None
    sweep_h, sweep_m = map(int, SWEEP_AT.split(":"))
    while True:
        try:
            conn = psycopg2.connect(DB)
            conn.set_session(autocommit=False)
            lconn = psycopg2.connect(DB)
            lconn.set_session(autocommit=True)
            lconn.cursor().execute("LISTEN eir")
            while True:
                now = dt.datetime.now(TZ)
                if ROUTINE_CHECKS and time.time() - last_scan >= SCAN_EVERY_S:
                    scan_all(conn)
                    last_scan = time.time()
                if ROUTINE_CHECKS and (now.hour, now.minute) >= (sweep_h, sweep_m) and last_sweep_day != now.date():
                    n = nightly_sweep(conn)
                    log(f"nightly sweep: {n} containers to check at APM today")
                    last_sweep_day = now.date()
                while work_queue(conn):
                    pass
                # Sleep until a NOTIFY, the next scan, or a retry comes due (max 5 min).
                if select.select([lconn], [], [], 300) != ([], [], []):
                    lconn.poll()
                    lconn.notifies.clear()
        except psycopg2.OperationalError as e:
            log("database unavailable:", str(e).splitlines()[0][:150], "- retrying in 30 s")
            time.sleep(30)
        except Exception:
            log("loop error:\n" + traceback.format_exc())
            time.sleep(60)


if __name__ == "__main__":
    if "--once" in sys.argv or "--queue" in sys.argv:
        c = psycopg2.connect(DB)
        if "--once" in sys.argv:
            scan_all(c)
        while work_queue(c):
            pass
    else:
        loop()
