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

APM (eirinquiry.apmterminals.com) searches a +-3 day window around the date given: one ticket in
the window -> the ticket itself; several -> a pick list (interchange no., time, trucking company,
move) where each row opens its ticket; none -> blank. So one search per request: from a list we
open and save every ticket that is ours (trucking company) and skip other companies' (reused
container), and any of ours saved already.

YTI (Yusen) tickets come from Lynx (lynx.yti.com), which needs our sign-in (Terminal Logins page,
site "yti"); see yti.py. A YTI request searches the container once (Lynx returns all of its
transactions), saves each of our moves' CTR EIR, and is found when one answers it.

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

import yti

DB = os.getenv("DATABASE_URL", "postgresql://tms:tms_secret_password@tms-postgres:5432/tms_main")
BROKER_DB = os.getenv("BROKER_DATABASE_URL", DB.rsplit("/", 1)[0] + "/broker_sheets")
DOCS = Path(os.getenv("DOCS_DIR", "/docs"))
TENANT = os.getenv("EIR_TENANT_ID", "00000000-0000-0000-0000-000000000001")
TZ = ZoneInfo("America/Los_Angeles")
SCAN_EVERY_S = int(os.getenv("EIR_SCAN_EVERY_MIN", "30")) * 60
SWEEP_AT = os.getenv("EIR_SWEEP_AT", "23:30")          # local time, daily
LOOKBACK_DAYS = int(os.getenv("EIR_LOOKBACK_DAYS", "30"))
PAUSE_S = float(os.getenv("EIR_PAUSE_S", "2"))
MAX_PER_BATCH = int(os.getenv("EIR_MAX_PER_BATCH", "3"))   # lookups a worker claims at a time
# Searches run in parallel: each worker is its own process + browser and claims lookups with a
# lease (next_try_at pushed 20 min ahead) so no two work the same one. APM's search is ~60 s of
# waiting on their side, so workers mostly sleep.
WORKERS = int(os.getenv("EIR_WORKERS", "1"))
# Stopgap until the driver trigger (migration 027) covers every APM move; then set to 0 and remove.
ROUTINE_CHECKS = os.getenv("EIR_ROUTINE_CHECKS", "1") != "0"
# Our trucker code(s) on APM tickets. A ticket for anyone else is a reused container, not ours.
OUR_TRUCKERS = {c.strip().upper() for c in os.getenv("EIR_OUR_TRUCKERS", "LLOV").split(",") if c.strip()}
# The same company as named in APM's pick list (which shows names, not codes).
OUR_TRUCKER_NAMES = [n.strip().upper() for n in os.getenv("EIR_OUR_TRUCKER_NAMES", "LAND AIR SEA").split(",") if n.strip()]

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

def add_request(cur, container, kind, event_date, source, note=None, user=None, terminal="APM"):
    """Idempotent: one request per (terminal, container, kind, date)."""
    container = (container or "").strip().upper()
    if not CONTAINER_RE.match(container) or not event_date:
        return False
    cur.execute("""INSERT INTO eir_requests (tenant_id, terminal, container, kind, event_date, source, source_note, requested_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, terminal, container, kind, event_date) DO NOTHING""",
                (TENANT, terminal, container, kind, event_date, source, note, user))
    return cur.rowcount > 0


OUT_MOVES, IN_MOVES = ("load_out", "empty_out"), ("empty_in", "load_in")


def covered(cur, container, kind, d, terminal="APM"):
    """Why this search isn't needed any more, or None. Containers are reused, so once the ticket
    for a move is found we stop looking for that container around that date. Manual ('around')
    lookups always run: someone asked."""
    if kind == "out":
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = %s AND move = ANY(%s)
                        AND arrived_at::date BETWEEN %s AND %s LIMIT 1""",
                    (container, terminal, list(OUT_MOVES), d - dt.timedelta(days=6), d + dt.timedelta(days=1)))
        r = cur.fetchone()
        return f"already have its out-gate ticket {r[0]}" if r else None
    if kind == "in":
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = %s AND move = ANY(%s)
                        AND arrived_at::date BETWEEN %s AND %s LIMIT 1""",
                    (container, terminal, list(IN_MOVES), d - dt.timedelta(days=1), d + dt.timedelta(days=6)))
        r = cur.fetchone()
        return f"already have its in-gate ticket {r[0]}" if r else None
    if kind == "day":
        # Sweep / driver trigger: done once the container is back after its last out-gate.
        cur.execute("""SELECT move, ticket_no, arrived_at FROM eir_tickets WHERE container = %s AND terminal = %s
                        AND arrived_at::date <= %s ORDER BY arrived_at DESC LIMIT 1""", (container, terminal, d))
        r = cur.fetchone()
        if r and r[0] in IN_MOVES:
            return f"container is back (in-gate ticket {r[1]} on {r[2]:%m/%d})"
        cur.execute("""SELECT ticket_no FROM eir_tickets WHERE container = %s AND terminal = %s
                        AND arrived_at::date = %s LIMIT 1""", (container, terminal, d))
        r = cur.fetchone()
        return f"already have ticket {r[0]} for that day" if r else None
    return None


def wanted(kind, d, move, day):
    """Does a ticket of ours (move, arrival day) answer a request of this kind for date d?"""
    near = abs((day - d).days) <= 3
    if kind == "out":
        return move in OUT_MOVES and near
    if kind == "in":
        return move in IN_MOVES and near
    if kind == "day":
        return day == d
    return near                                  # around


# ── Sources ───────────────────────────────────────────────────────────────────

def scan_broker(conn):
    """Broker sheet rows at APM / YTI: actual out-gate date -> 'out'; in-gate date returned there -> 'in'."""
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
        # YTI (Yusen): same rules, tickets from Lynx
        if yti.NAMES.match(d.get("TERMINAL") or ""):
            og = parse_mdy(d.get("Actual Out-gate Date (In Yard)"))
            if og and since <= og <= today():
                n += add_request(cur, c, "out", og, "broker", "broker sheet: actual out-gate date", terminal="YTI")
        if ig and since <= ig <= today() and yti.NAMES.match(d.get("Return Location") or ""):
            n += add_request(cur, c, "in", ig, "broker", "broker sheet: in-gate date, returned to YTI", terminal="YTI")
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


def apm_open(page, container, d):
    """Search APM for a container around date d (the site covers d-3 .. d+3).
    Returns 'ticket' (one ticket in the window, shown in full), 'list' (several: a pick list
    with interchange no., activity time, trucking company and move) or 'blank' (none)."""
    page.goto(APM_URL, wait_until="domcontentloaded", timeout=60000)
    page.select_option("#ddlLocation", APM_LOCATION)
    page.fill("#txtArrivalDate", d.strftime("%m/%d/%Y"))
    page.fill("#txtChassisOrContainer", container)
    # The search is a full form post; APM's bot check runs first, so the result page takes
    # ~20 s. Wait for that page to finish loading, then see what it holds.
    with page.expect_navigation(wait_until="load", timeout=120000):
        page.click("#btnGenerate")
    try:
        page.wait_for_selector("#fvTicket_Label3, #gvPickList", timeout=5000)
    except Exception:
        # Only APM's own "no ticket" message counts as nothing found. Anything else (a bot-check
        # page, an error page) is an error, so the lookup is retried instead of closed as "none".
        if "No ticket was found" in (page.inner_text("body") or ""):
            return "blank"
        raise RuntimeError("APM returned an unexpected page (no ticket, list or 'no ticket' message)")
    return "list" if page.locator("#gvPickList").count() else "ticket"


def read_list(page):
    rows = page.evaluate("""() => [...document.querySelectorAll('#gvPickList tr')].slice(1).map(tr => ({
        cells: [...tr.cells].map(c => c.innerText.replace(/\\s+/g, ' ').trim()),
        link: (tr.querySelector('a[id]') || {}).id || null }))""")
    out = []
    for r in rows:
        c = r["cells"] + [""] * 5
        try:
            at = dt.datetime.strptime(c[1], "%m/%d/%Y %I:%M:%S %p")
        except ValueError:
            at = None
        out.append({"interchange": c[0], "at": at, "trucker": c[2], "move_raw": c[3],
                    "move": MOVES.get(c[3].upper(), "other"), "link": r["link"]})
    return out


def is_ours(trucker_name):
    t = (trucker_name or "").upper()
    return any(n in t for n in OUR_TRUCKER_NAMES)


def read_ticket(page):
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
    return {k: (v.strip() if isinstance(v, str) else v) or (None if isinstance(v, str) else v) for k, v in data.items()}


def saved_for(cur, container, at, interchange):
    """Ticket id we already hold for this list row (by interchange no. or container + arrival minute)."""
    cur.execute("""SELECT id FROM eir_tickets WHERE terminal = 'APM' AND (interchange_no = %s OR
                   (container = %s AND arrived_at = date_trunc('minute', %s::timestamp))) LIMIT 1""",
                (interchange, container, at))
    r = cur.fetchone()
    return r[0] if r else None


def save_files(page, data, d, container):
    """PNG + PDF + HTML of the ticket on screen. Only called once the ticket is accepted as ours."""
    rel = f"{TENANT}/eir/APM/{(data['arrived_at'] or dt.datetime.combine(d, dt.time())).strftime('%Y/%m')}"
    base = f"{(data['arrived_at'] or d).strftime('%Y-%m-%d')}_{data['container'] or container}_{data['move']}_{data['ticket_no']}"
    (DOCS / rel).mkdir(parents=True, exist_ok=True)
    page.locator("#RptView").screenshot(path=str(DOCS / rel / f"{base}.png"))
    page.pdf(path=str(DOCS / rel / f"{base}.pdf"), format="Letter", print_background=True)
    (DOCS / rel / f"{base}.html").write_text(page.locator("#RptView").evaluate("e => e.outerHTML"))
    data.update(pdf_path=f"{rel}/{base}.pdf", png_path=f"{rel}/{base}.png", html_path=f"{rel}/{base}.html")


def save_ticket(cur, data, searched, terminal="APM", location=APM_LOCATION):
    cols = ["ticket_no", "move_raw", "move", "container", "size", "type", "height", "chassis", "chassis_size_type",
            "line_code", "line_name", "trucker_code", "trucker_name", "arrived_at", "departed_at", "vessel", "voyage",
            "vessel_call", "port", "release_no", "genset", "driver_id", "driver_name", "temp", "scale_wt", "seals",
            "pdf_path", "png_path", "html_path", "interchange_no"]
    vals = [data.get(c) for c in cols]
    cur.execute(f"""
        INSERT INTO eir_tickets (tenant_id, terminal, location, {', '.join(cols)}, fields, searched_date)
        VALUES (%s, %s, %s, {', '.join(['%s'] * len(cols))}, %s, %s)
        ON CONFLICT (terminal, location, ticket_no) DO UPDATE SET
            {', '.join(f'{c} = EXCLUDED.{c}' if c != 'interchange_no' else 'interchange_no = COALESCE(EXCLUDED.interchange_no, eir_tickets.interchange_no)' for c in cols if c != 'ticket_no')},
            fields = EXCLUDED.fields, fetched_at = now()
        RETURNING id, (xmax = 0)""",
                [TENANT, terminal, location, *vals, psycopg2.extras.Json(data["fields"], dumps=lambda o: json.dumps(o, default=str)), searched])
    return cur.fetchone()


# ── Worker ────────────────────────────────────────────────────────────────────

def accept_and_save(page, cur, container, kind, d, sd, data, found):
    """Keep the ticket on screen if it is ours and for this container; note it in `found` when it
    answers the request. Other companies' tickets (reused containers) are not kept."""
    who = (data.get("trucker_code") or "").upper()
    if data["container"] and data["container"] != container:
        raise RuntimeError(f"site returned {data['container']} for {container}")
    if OUR_TRUCKERS and who not in OUR_TRUCKERS:
        log(f"{container}: ticket {data['ticket_no']} {data['move_raw']} is {data.get('trucker_name') or who}, not ours")
        return False
    save_files(page, data, sd, container)
    tid, new = save_ticket(cur, data, sd)
    day = (data["arrived_at"] or data["departed_at"] or dt.datetime.combine(sd, dt.time())).date()
    hit = wanted(kind, d, data["move"], day)
    if hit:
        found.append(tid)
    log(f"{container} {kind} {d}: ticket {data['ticket_no']} {data['move_raw']} {data['arrived_at']} "
        f"({'new' if new else 'already saved'}{'' if hit else ', saved but not the move asked for'})")
    return True


def due_requests(conn, limit, terminal="APM"):
    cur = conn.cursor()
    # Claim (lease) so parallel workers never pick the same lookup; the outcome update
    # overwrites next_try_at, and a crashed worker's lookups come back after 20 minutes.
    cur.execute("""UPDATE eir_requests r SET next_try_at = now() + interval '20 minutes'
                     FROM (SELECT id FROM eir_requests
                            WHERE status = 'pending' AND next_try_at <= now() AND terminal = %s
                            ORDER BY (source = 'manual') DESC, event_date, id
                            LIMIT %s FOR UPDATE SKIP LOCKED) due
                    WHERE r.id = due.id
                RETURNING r.id, r.container, r.kind, r.event_date, r.attempts, r.source""", (terminal, limit))
    rows = sorted(cur.fetchall(), key=lambda r: (r[5] != "manual", r[3], r[0]))
    conn.commit()   # also ends the transaction: otherwise now() stays frozen and retries never come due
    return rows


def any_due(conn, terminal="APM"):
    cur = conn.cursor()
    cur.execute("""SELECT count(*) FROM eir_requests WHERE status = 'pending' AND next_try_at <= now()
                    AND terminal = %s""", (terminal,))
    n = cur.fetchone()[0]
    conn.commit()
    return n


def run_workers(conn):
    """Work the queue with up to WORKERS parallel processes (each: python eir.py --queue). YTI lookups
    run here, one Lynx session at a time (one search per container, few of them)."""
    if any_due(conn, "YTI"):
        while work_queue_yti(conn):
            pass
    n = min(WORKERS, any_due(conn))
    if n <= 1:
        while work_queue(conn):
            pass
        return
    import subprocess
    log(f"{n} workers")
    procs = [subprocess.Popen([sys.executable, "-u", __file__, "--queue"]) for _ in range(n)]
    for pr in procs:
        pr.wait()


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
                sd = d                                  # one search: APM covers d-3 .. d+3
                t0 = time.time()
                result = "error"
                try:
                    result = apm_open(page, container, sd)
                    if result == "ticket":
                        tickets = [read_ticket(page)]
                    elif result == "list":
                        tickets = []                    # each of ours is opened and saved below
                        rows = read_list(page)
                        mine = [r for r in rows if is_ours(r["trucker"])]
                        if len(mine) < len(rows):
                            other = (f"{len(rows) - len(mine)} other ticket(s) in that window belong to other truckers "
                                     f"(reused container)")
                        for r in mine:
                            tid = saved_for(cur, container, r["at"], r["interchange"])
                            if tid:
                                if r["at"] and wanted(kind, d, r["move"], r["at"].date()):
                                    found.append(tid)
                                continue
                            with page.expect_navigation(wait_until="load", timeout=120000):
                                page.click(f"#{r['link']}")
                            page.wait_for_selector("#fvTicket_Label3", timeout=15000)
                            data = read_ticket(page)
                            data["interchange_no"] = r["interchange"]
                            accept_and_save(page, cur, container, kind, d, sd, data, found)   # saved while on screen
                            page.go_back(wait_until="load", timeout=60000)
                            time.sleep(PAUSE_S)
                    else:
                        tickets = []
                    for data in tickets:               # single-ticket page
                        if not accept_and_save(page, cur, container, kind, d, sd, data, found):
                            other = (f"ticket {data['ticket_no']} ({data['move_raw']} {data['arrived_at'] or ''}) "
                                     f"was {data.get('trucker_name') or data.get('trucker_code') or 'another trucker'}")
                except Exception as e:
                    result, err = "error", f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
                conn.commit()
                cur.execute("""INSERT INTO eir_searches (request_id, terminal, location, container, search_date, result,
                                                         ticket_id, error, duration_ms)
                               VALUES (%s, 'APM', %s, %s, %s, %s, %s, %s, %s)""",
                            (rid, APM_LOCATION, container, sd, result, found[0] if found else None, err,
                             int((time.time() - t0) * 1000)))
                conn.commit()
                time.sleep(PAUSE_S)
                if found:
                    cur.execute("""UPDATE eir_requests SET status = 'found', attempts = attempts + 1, ticket_ids = %s,
                                   last_error = NULL, done_at = now() WHERE id = %s""", (found, rid))
                elif err and attempts < 4:
                    cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                                   next_try_at = now() + interval '1 hour' WHERE id = %s""", (err, rid))
                elif d >= today() - dt.timedelta(days=1) and attempts < 4 and source != "sweep":
                    # Recent: the ticket may not be posted yet, or a second move may land in the window.
                    # Not for the nightly sweep: it runs after the day's moves, and the next night's
                    # search (±3 days) covers anything posted late, so one search per night is enough.
                    cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                                   next_try_at = now() + interval '3 hours' WHERE id = %s""",
                                ("nothing found yet; trying again later", rid))
                else:
                    cur.execute("""UPDATE eir_requests SET status = %s, attempts = attempts + 1, last_error = %s,
                                   done_at = now() WHERE id = %s""",
                                ("error" if err else "none",
                                 err or other or "APM shows no ticket of ours for that move around that date", rid))
                    if not err:
                        log(f"{container} {kind} {d}: nothing found")
                conn.commit()
                done += 1
        finally:
            browser.close()
    return done


def finish(conn, cur, rid, container, kind, d, attempts, source, found, err, other, where):
    """Record a lookup's outcome (shared by the terminals)."""
    if found:
        cur.execute("""UPDATE eir_requests SET status = 'found', attempts = attempts + 1, ticket_ids = %s,
                       last_error = NULL, done_at = now() WHERE id = %s""", (found, rid))
    elif err and attempts < 4:
        cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                       next_try_at = now() + interval '1 hour' WHERE id = %s""", (err, rid))
    elif d >= today() - dt.timedelta(days=1) and attempts < 4 and source != "sweep":
        cur.execute("""UPDATE eir_requests SET attempts = attempts + 1, last_error = %s,
                       next_try_at = now() + interval '3 hours' WHERE id = %s""", ("nothing found yet; trying again later", rid))
    else:
        cur.execute("""UPDATE eir_requests SET status = %s, attempts = attempts + 1, last_error = %s,
                       done_at = now() WHERE id = %s""",
                    ("error" if err else "none", err or other or f"{where} shows no ticket of ours for that move around that date", rid))
        if not err:
            log(f"{container} {kind} {d}: nothing found at {where}")
    conn.commit()


def work_queue_yti(conn):
    """YTI lookups: sign in to Lynx once, then per container one search (all its transactions);
    every move of ours gets its CTR EIR saved; the request is found when one answers it."""
    reqs = due_requests(conn, 10, "YTI")
    if not reqs:
        return 0
    from playwright.sync_api import sync_playwright
    done = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
        try:
            ctx = browser.new_context(viewport={"width": 1100, "height": 900}, locale="en-US", timezone_id="America/Los_Angeles")
            page = ctx.new_page()
            login_err = None
            try:
                login = yti.get_login(conn)
                if not login:
                    login_err = "no YTI Lynx login saved (Terminal Logins page)"
                else:
                    yti.sign_in(page, login)
            except Exception as e:
                login_err = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
                if login:
                    login_err = login_err.replace(login[1], "•••")
            searched = {}
            for rid, container, kind, d, attempts, source in reqs:
                cur = conn.cursor()
                why = covered(cur, container, kind, d, "YTI")
                if why:
                    cur.execute("""UPDATE eir_requests SET status = 'skipped', last_error = %s, done_at = now()
                                   WHERE id = %s""", (why, rid))
                    conn.commit()
                    log(f"YTI {container} {kind} {d}: not searching, {why}")
                    continue
                found, err, other, t0, result = [], login_err, None, time.time(), "error"
                if not err:
                    try:
                        rows = searched.get(container)
                        if rows is None:
                            rows = searched[container] = yti.search(page, container)
                            time.sleep(PAUSE_S)
                        result = "list" if rows else "none"
                        mine = [r for r in rows if any(n in r["trucker"].upper() for n in OUR_TRUCKER_NAMES)]
                        if len(mine) < len(rows):
                            other = f"{len(rows) - len(mine)} transaction(s) of this container belong to other truckers (reused container)"
                        for r in mine:
                            doc = next((x for x in r["docs"] if "EIR" in x["type"].upper()), None)
                            if not doc or r["equipment"] != container:
                                continue
                            cur.execute("""SELECT id, move, arrived_at, extra_docs, html_path, move_raw, container, ticket_no, departed_at
                                             FROM eir_tickets WHERE terminal = 'YTI' AND location = %s
                                            AND (ticket_no = %s OR interchange_no = %s) LIMIT 1""",
                                        (yti.LOCATION, r["trans"], r["trans"]))
                            have = cur.fetchone()
                            if have:
                                if have[2] and wanted(kind, d, have[1], have[2].date()):
                                    found.append(have[0])
                                if not have[3] and have[4] and len(r["docs"]) > 1:   # saved before other docs were kept
                                    rel, base = have[4].rsplit("/", 1)[0], have[4].rsplit("/", 1)[1][:-5]
                                    extra = yti.save_other_docs(page, ctx, r, {"move": have[1], "move_raw": have[5], "container": have[6],
                                                                               "ticket_no": have[7], "arrived_at": have[2], "departed_at": have[8]},
                                                                DOCS, rel, base)
                                    cur.execute("UPDATE eir_tickets SET extra_docs = %s WHERE id = %s", (json.dumps(extra), have[0]))
                                    log(f"YTI {container}: added {', '.join(x['type'] for x in extra) or 'no'} other docs to ticket {have[7]}")
                                continue
                            html = yti.ticket_html(page, r, doc)
                            data = yti.parse_ticket(html, r)
                            if OUR_TRUCKERS and (data["trucker_code"] or "") not in OUR_TRUCKERS:
                                log(f"YTI {container}: ticket {data['ticket_no']} is {data['trucker_code']}, not ours")
                                continue
                            at = data["arrived_at"] or dt.datetime.combine(d, dt.time())
                            rel = f"{TENANT}/eir/YTI/{at:%Y/%m}"
                            base = f"{at:%Y-%m-%d}_{container}_{data['move']}_{data['ticket_no']}"
                            (DOCS / rel).mkdir(parents=True, exist_ok=True)
                            (DOCS / rel / f"{base}.html").write_text(html)
                            yti.render(ctx, html, str(DOCS / rel / f"{base}.png"), str(DOCS / rel / f"{base}.pdf"), data)
                            data.update(pdf_path=f"{rel}/{base}.pdf", png_path=f"{rel}/{base}.png", html_path=f"{rel}/{base}.html")
                            tid, new = save_ticket(cur, data, d, "YTI", yti.LOCATION)
                            extra = yti.save_other_docs(page, ctx, r, data, DOCS, rel, base)   # e.g. CTR PKUP (pickup slip)
                            cur.execute("UPDATE eir_tickets SET extra_docs = %s WHERE id = %s", (json.dumps(extra), tid))
                            hit = wanted(kind, d, data["move"], at.date())
                            if hit:
                                found.append(tid)
                            log(f"YTI {container} {kind} {d}: ticket {data['ticket_no']} {data['move_raw']} {data['arrived_at']} "
                                f"({'new' if new else 'already saved'}{'' if hit else ', saved but not the move asked for'})")
                            time.sleep(PAUSE_S)
                    except Exception as e:
                        result, err = "error", f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
                conn.commit()
                cur.execute("""INSERT INTO eir_searches (request_id, terminal, location, container, search_date, result,
                                                         ticket_id, error, duration_ms)
                               VALUES (%s, 'YTI', %s, %s, %s, %s, %s, %s, %s)""",
                            (rid, yti.LOCATION, container, d, result, found[0] if found else None, err,
                             int((time.time() - t0) * 1000)))
                conn.commit()
                finish(conn, cur, rid, container, kind, d, attempts, source, found, err, other, "YTI (Lynx)")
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
            # No workers are alive at start, so claims left by a restart are stale: release them.
            # (A claim is a future next_try_at on a lookup not tried yet; retries have attempts > 0.)
            c0 = conn.cursor()
            c0.execute("""UPDATE eir_requests SET next_try_at = now() WHERE status = 'pending' AND attempts = 0
                           AND next_try_at > now() AND next_try_at <= now() + interval '20 minutes'
                           AND source <> 'trigger'""")
            if c0.rowcount:
                log(f"released {c0.rowcount} lookups claimed before the restart")
            conn.commit()
            while True:
                now = dt.datetime.now(TZ)
                if ROUTINE_CHECKS and time.time() - last_scan >= SCAN_EVERY_S:
                    scan_all(conn)
                    last_scan = time.time()
                if ROUTINE_CHECKS and (now.hour, now.minute) >= (sweep_h, sweep_m) and last_sweep_day != now.date():
                    n = nightly_sweep(conn)
                    log(f"nightly sweep: {n} containers to check at APM today")
                    last_sweep_day = now.date()
                run_workers(conn)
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
