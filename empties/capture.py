"""Capture terminal empty-receiving and gate schedules, as evidence for per diem disputes.

Runs headless in the tms-empties container. On a timer (and on "Capture now" requests from
the TMS page) it visits each source page, saves a full-page screenshot, the page text and,
for APM, the posted PDF plus a rendered image of it, and parses the schedule into rows:

    {date: "2026-11-27", shift: "1st", line: "HMM", line_raw: "HYUNDAI", size: "40HC",
     size_raw: "40' HC", status: "open|dual|single|closed|na|tba|other", raw: "YES-D"}

Gate schedules give rows with line/size null (the whole gate open or closed).

Storage (table empty_captures, migration 023): one row per version of a page. Unchanged
checks only bump last_seen_at/seen_count. A screenshot is kept for every new version and for
the first check of each day, so there is always same-day visual proof.

    python capture.py --loop          the service
    python capture.py --once [keys]   one pass, e.g. --once its_empty yti_empty
"""

import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras
import pymupdf
from playwright.sync_api import sync_playwright

import portals

DB = os.getenv("DATABASE_URL", "postgresql://tms:tms_secret_password@tms-postgres:5432/tms_main")
ROOT = Path(os.getenv("CAPTURE_DIR", "/captures"))
TZ = ZoneInfo(os.getenv("TMS_TZ", "America/Los_Angeles"))
EVERY_MIN = int(os.getenv("CAPTURE_EVERY_MIN", "60"))
IMAGE_DPI = int(os.getenv("PDF_IMAGE_DPI", "300"))   # APM schedule PDF -> PNG
HOURS = tuple(int(h) for h in os.getenv("CAPTURE_HOURS", "4-22").split("-"))   # local, inclusive
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOURCES = [
    {"key": "its_empty", "terminal": "ITS", "kind": "empty",
     "url": "https://www.itslb.com/empty-receiving-updates/"},
    {"key": "yti_empty", "terminal": "YTI", "kind": "empty",
     "url": "https://yti.com/terminal-schedules/empty-receiving-schedule/"},
    {"key": "apm_empty", "terminal": "APM", "kind": "empty",
     "url": "https://www.apmterminals.com/en/los-angeles/practical-information/empty-receivables-and-open-areas"},
    {"key": "trapac_empty", "terminal": "TRAPAC", "kind": "empty",
     "url": "https://losangeles.trapac.com/empty-returns/"},
    {"key": "lbct_empty", "terminal": "LBCT", "kind": "empty",
     "url": "https://portal.lbct.com/Operations/EmptyRestrictions"},
    {"key": "tti_gate", "terminal": "TTI", "kind": "gate",
     "url": "https://www.totalterminals.com/gate-schedule"},
    {"key": "yti_gate", "terminal": "YTI", "kind": "gate",
     "url": "https://yti.com/terminal-schedules/gate-schedule/"},
    {"key": "apm_vessel", "terminal": "APM", "kind": "vessel",
     "url": "https://www.apmterminals.com/track-and-trace/vessel-schedule?terminal=USLAX"},
    # Behind a login (Terminal Logins page; portals.py signs in). One sign-in per site per pass.
    {"key": "fms_empty", "terminal": "FMS", "kind": "empty", "login": "fenix",
     "url": "https://portal.fenixmarineservices.com/apptmt-app/defalutmain/emptygateschedule"},
    {"key": "fms_gate", "terminal": "FMS", "kind": "gate", "login": "fenix",
     "url": "https://portal.fenixmarineservices.com/apptmt-app/defalutmain/gateschedule"},
    {"key": "ets_empty", "terminal": "EVERPORT", "kind": "empty", "login": "etslink",
     "url": "https://www.etslink.com/"},
    {"key": "ets_gate", "terminal": "EVERPORT", "kind": "gate", "login": "etslink",
     "url": "https://www.etslink.com/"},
    # SSA's Tideworks Forecast sites: an "EMPTY RECEIVING" article and an "Hours" page.
    {"key": "pct_empty", "terminal": "PCT", "kind": "empty", "login": "tw_pct",
     "url": "https://pct.tideworks.com/fc-PCT/home/default.do"},
    {"key": "pct_gate", "terminal": "PCT", "kind": "gate", "login": "tw_pct",
     "url": "https://pct.tideworks.com/fc-PCT/home/default.do?method=hours"},
    {"key": "piera_empty", "terminal": "PIERA", "kind": "empty", "login": "tw_piera",
     "url": "https://piera.tideworks.com/fc-PA/home/default.do"},
    {"key": "piera_gate", "terminal": "PIERA", "kind": "gate", "login": "tw_piera",
     "url": "https://piera.tideworks.com/fc-PA/home/default.do?method=hours"},
]
LOGIN_LABEL = {"yti": "YTI Lynx", "its": "ITS TMS", "tw_pct": "PCT Forecast", "tw_piera": "Pier A Forecast", "fenix": "Fenix", "etslink": "ETSLink", "piertrucker": "Pier Trucker",
               "portsamerica": "Ports America", "emodal": "eModal"}


def log(*a):
    print(dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ── Normalisation ─────────────────────────────────────────────────────────────

LINES = [  # (canonical, patterns matched against the upper-cased label)
    ("ONE", [r"^ONE\b", r"OCEAN NETWORK"]),
    ("YML", [r"\bYML\b", r"YANG\s*MING"]),
    ("HMM", [r"\bHMM\b", r"HYUNDAI", r"^HDM$"]),
    ("ZIM", [r"\bZIM\b"]),
    ("WHL", [r"\bWHL\b", r"WAN\s*HAI"]),
    ("HLC", [r"\bHLC\b", r"\bHAP\b", r"HAPAG"]),
    ("MSC", [r"\bMSC\b"]),
    ("MAERSK", [r"MAERSK", r"\bMSK\b", r"^MAE$"]),
    ("EMC", [r"EVERGREEN", r"\bEMC\b", r"^EGL$", r"^EGR$"]),
    ("COSCO", [r"COSCO", r"^COS$"]),
    ("OOCL", [r"OOCL", r"^OOL$", r"^OCL$"]),
    ("APL", [r"^APL$"]),             # Fenix lists APL and CMA as separate rows
    ("CMA", [r"CMA", r"\bAPL\b"]),
    ("ANL", [r"^ANL$"]),            # listed separately at LBCT; APM's "CMA-CGM + USL+ ANL" stays CMA
    ("CUL", [r"^CUL$", r"CHINA UNITED"]),
    ("SML", [r"SM\s*LINE", r"\bSML\b"]),
    ("MATSON", [r"MATSON", r"^MAT$"]),
]


def norm_line(raw):
    u = re.sub(r"\s+", " ", (raw or "").upper()).strip()
    for canon, pats in LINES:
        if any(re.search(p, u) for p in pats):
            return canon
    return u or None


def norm_size(raw):
    u = re.sub(r"[\s']", "", (raw or "").upper())
    table = {"20": "20", "20D": "20", "20DV": "20", "20ST": "20",
             "40": "40", "40ST": "40", "40STD": "40", "40D": "40", "40DV": "40",
             "40HC": "40HC", "40H": "40HC", "40HQ": "40HC",
             "45": "45", "45H": "45", "45HC": "45",
             "20REEFER": "20RF", "20RF": "20RF", "20RH": "20RF",
             "40REEFER": "40RF", "40RF": "40RF", "40RH": "40RF",
             "OPENTOP": "OT", "FLATRACKS": "FR", "FLATRACK": "FR", "20FR": "20FR", "40FR": "40FR",
             "SPECIALEQP": "SPECIAL", "SPECIAL": "SPECIAL", "SPECIALEQT": "SPECIAL",
             # Fenix
             "20RFR": "20RF", "40RFR": "40RF",
             # Tideworks (PCT, Pier A)
             "20DR": "20", "40DR": "40", "40DH": "40HC", "45DH": "45", "SPECIALTY": "SPECIAL",
             # TraPac
             "20SD86": "20", "40SD86": "40", "40SD96": "40HC", "45SD96": "45",
             "20RF&40RF": "RF", "20&40OPENTOP": "OT", "20&40FLATRACK": "FR",
             # LBCT
             "20GP": "20", "40GP": "40", "40HQ": "40HC", "45HQ": "45"}
    if u in table:
        return table[u]
    if "OT" in u:
        return u.split("/")[0]   # 20OT/OH -> 20OT
    return u or None


def norm_status(raw):
    u = re.sub(r"\s+", " ", (raw or "").upper()).strip()
    if not u:
        return None
    if u in ("YES-D", "DUAL", "DUALS") or ("DUAL" in u and not u.startswith(("YES", "OPEN"))):
        return "dual"
    if u == "YES-S":
        return "single"
    if u in ("YES", "OPEN") or u.startswith("FULL SERVICE") or u.startswith("OPEN"):
        return "open"
    if u in ("NO", "N") or "CLOSED" in u:
        return "closed"
    if u in ("N/A", "NA"):
        return "na"
    if u.startswith("TBA") or u == "TBD":
        return "tba"
    return "other"


def row(date, shift, status_raw, line_raw=None, size_raw=None):
    return {"date": date, "shift": shift,
            "line": norm_line(line_raw) if line_raw else None, "line_raw": line_raw,
            "size": norm_size(size_raw) if size_raw else None, "size_raw": size_raw,
            "status": norm_status(status_raw), "raw": (status_raw or "").strip()}


MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def infer_year(month, day, today):
    """Dates posted without a year: pick the year that puts it nearest to today."""
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            d = dt.date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - today).days) < abs((best - today).days):
            best = d
    return best.isoformat() if best else None


def parse_date(s, today):
    s = s.strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
    if m:
        y = int(m[3]); y += 2000 if y < 100 else 0
        return dt.date(y, int(m[1]), int(m[2])).isoformat()
    m = re.search(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+(\d{1,2})(?:ST|ND|RD|TH)?\b", s.upper())
    if m:
        return infer_year(MONTHS[m[1]], int(m[2]), today)
    return None


def shift_name(s):
    s = (s or "").strip().lower()
    return {"1st": "1st", "2nd": "2nd", "3rd": "3rd", "1": "1st", "2": "2nd", "3": "3rd"}.get(s)


# ── Table grids (rowspan/colspan expanded, in the browser) ─────────────────────

GRID_JS = """
(root) => {
  const out = [];
  for (const t of root.querySelectorAll('table')) {
    const grid = [];
    [...t.rows].forEach((tr, r) => {
      grid[r] = grid[r] || [];
      let c = 0;
      for (const cell of tr.cells) {
        while (grid[r][c] !== undefined) c++;
        const txt = cell.innerText.replace(/\\s+/g, ' ').trim();
        const rs = cell.rowSpan || 1, cs = cell.colSpan || 1;
        for (let i = 0; i < rs; i++) for (let j = 0; j < cs; j++) {
          grid[r + i] = grid[r + i] || [];
          grid[r + i][c + j] = txt;
        }
        c += cs;
      }
    });
    // Nearest heading-ish text before the table (ITS puts the date there).
    let before = '', el = t;
    for (let k = 0; k < 6 && el && !before; k++) {
      let p = el.previousElementSibling;
      while (p && !before) { before = (p.innerText || '').trim(); p = p.previousElementSibling; }
      el = el.parentElement;
    }
    out.push({ before: before.slice(-200), rows: grid.map(r => Array.from(r, v => v ?? '')) });
  }
  return out;
}
"""


def parse_shift_grid(rows, today, date_hint=None):
    """Tables with a row of 1st/2nd shift labels. The row above it holds either dates
    (YTI: one date per pair of columns, sizes in a left column) or sizes (ITS: one date
    for the whole table, sizes across the top)."""
    out = []
    head = None
    line_carry = None
    for i, r in enumerate(rows):
        cells = [c.strip() for c in r]
        joined = " ".join(c for c in cells if c)
        if re.search(r"empty receiving", joined, re.I) and parse_date(joined, today):
            date_hint = parse_date(joined, today)     # ITS: "Empty Receiving 11/27/2026" rows inside the table
            head = None
            continue
        shifts = {j: shift_name(c) for j, c in enumerate(cells) if shift_name(c)}
        if len(shifts) >= 2:
            top = rows[i - 1] if i > 0 else []
            first = min(shifts)
            dates = {j: parse_date(top[j], today) for j in shifts if j < len(top) and top[j]}
            if sum(1 for v in dates.values() if v) >= len(shifts) // 2:
                head = {"mode": "dates", "cols": {j: (dates.get(j), shifts[j]) for j in shifts}, "first": first}
            else:
                head = {"mode": "sizes", "first": first,
                        "cols": {j: (date_hint, shifts[j], top[j] if j < len(top) else "") for j in shifts}}
            line_carry = None
            continue
        if not head:
            continue
        left = [c for c in cells[:head["first"]] if c and not re.fullmatch(r"\d+", c)]
        vals = [(j, cells[j]) for j in head["cols"] if j < len(cells)]
        if not any(v for _, v in vals):
            continue
        if head["mode"] == "dates":
            if len(left) >= 2:
                line_carry, size = left[-2], left[-1]
            elif len(left) == 1:
                size = left[0]
            else:
                continue
            if not line_carry or not norm_size(size) or re.search(r"[a-z]{4,}", size):
                continue
            for j, v in vals:
                d, sh = head["cols"][j]
                if v and d:
                    out.append(row(d, sh, v, line_carry, size))
        else:
            if not left:
                continue
            line = left[-1]
            if line.lower() in ("shift", "size") or len(line) > 25:
                continue
            for j, v in vals:
                d, sh, size = head["cols"][j]
                if v:
                    out.append(row(d, sh, v, line, size))
    return out


# ── Per-source parsers ────────────────────────────────────────────────────────

def parse_its(page, today):
    out, notes = [], []
    for t in page.evaluate(GRID_JS, page.locator("body").element_handle()):
        # The date is in a heading before the table or in "Empty Receiving <date>" rows inside it.
        d = parse_date(t["before"], today) if "receiving" in t["before"].lower() else None
        got = parse_shift_grid(t["rows"], today, d)
        if any(r["date"] is None for r in got) or (not got and t["rows"]):
            notes.append("ITS table without a date")
        out += [r for r in got if r["date"]]
    return out, "; ".join(notes) or None


KNOWN_SIZES = {"20", "40", "40HC", "45", "20RF", "40RF", "RF", "OT", "FR", "20FR", "40FR", "SPECIAL"}


def heading_shift(text):
    m = re.search(r"SHIFT\s*(\d)|(\d)(?:ST|ND|RD|TH)\s+SHIFT", (text or "").upper())
    return shift_name(m[1] or m[2]) if m else None


def parse_line_tables(tables, today):
    """Pages with one table per day+shift: a heading like "Friday, November 27, 2026 - 1st
    Shift" (LBCT) or "LAX EMPTY RECEIVING FOR FRIDAY, NOVEMBER 27TH - SHIFT 1" (TraPac), then
    rows of shipping line x size. A table without its own header (LBCT splits some in two)
    continues the previous one. Duplicate tables (TraPac repeats them) are dropped."""
    out, seen = [], set()
    ctx = None   # (date, shift, {col: size_raw})
    for t in tables:
        rows = [[(c or "").replace("\u200b", "").strip() for c in r] for r in t["rows"]]
        before = (t["before"] or "").replace("\u200b", "")
        d, sh = parse_date(before, today), heading_shift(before)
        start = 0
        for i, r in enumerate(rows[:3]):
            cols = {j: c for j, c in enumerate(r) if norm_size(c) in KNOWN_SIZES}
            if len(cols) >= 2:
                if d and sh:
                    ctx = (d, sh, cols)
                elif ctx:
                    ctx = (ctx[0], ctx[1], cols)
                start = i + 1
                break
        else:
            if d and sh and ctx:
                ctx = (d, sh, ctx[2])
        if not ctx:
            continue
        date, shift, cols = ctx
        if start == 0:
            # No header of its own: only a continuation if its cells read like YES/NO/DUAL.
            vals = [r[j] for r in rows for j in cols if j < len(r) and r[j]]
            if not vals or sum(norm_status(v) != "other" for v in vals) < 0.8 * len(vals):
                continue
        for r in rows[start:]:
            if not r or not r[0] or len(r[0]) > 45:
                continue
            for j, size_raw in cols.items():
                v = r[j] if j < len(r) else ""
                if not v:
                    continue
                key = (date, shift, r[0], size_raw)
                if key in seen:
                    continue
                seen.add(key)
                out.append(row(date, shift, v, r[0], size_raw))
    return out


def parse_yti_sheet(frame, today):
    out = []
    for t in frame.evaluate(GRID_JS, frame.locator("body").element_handle()):
        out += parse_shift_grid(t["rows"], today)
    return out


def parse_tti_gate(text, today):
    out, day = [], None
    sec = text[text.find("Weekly Gate Schedule"):] if "Weekly Gate Schedule" in text else text
    for line in sec.splitlines():
        s = line.strip()
        m = re.match(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\s*-\s*(.+)$", s)
        if m:
            day = parse_date(m[2], today)
            continue
        m = re.match(r"^(\d{4})\s*-\s*(\d{4})\s*\**\s*(.*)$", s)
        if m and day:
            start = int(m[1][:2])
            sh = "1st" if 5 <= start < 15 else "2nd" if 15 <= start < 24 else "3rd"
            out.append({**row(day, sh, m[3] or ""), "hours": f"{m[1]}-{m[2]}"})
    return out


def parse_yti_gate(text, today):
    out, day = [], None
    for line in text.splitlines():
        s = line.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            day = s
            continue
        m = re.match(r"^(1st|2nd|3rd)\s*:\s*(.+)$", s, re.I)
        if m and day:
            out.append(row(day, m[1].lower(), m[2]))
    return out


FENIX_SHIFT = {"TODAY": "1st", "TONIGHT": "2nd", "TOMORROW": "1st"}


def parse_fenix_empty(data):
    """fetchEmptyReceiveGateSchedule: [{transactionDate, dayOrNight: Today|Tonight|Tomorrow, lineOps:[{lineOp, isoType, status}]}]"""
    out = []
    for blk in data or []:
        sh = FENIX_SHIFT.get((blk.get("dayOrNight") or "").upper())
        for o in blk.get("lineOps") or []:
            out.append(row(blk.get("transactionDate"), sh, o.get("status"), o.get("lineOp"), o.get("isoType")))
    return out


def parse_fenix_gate(data):
    """fetchGateSchedule: [{shift: 'Day Shift'|'Night Shift', statusList:[{date, state}]}]"""
    out = []
    for blk in data or []:
        sh = "1st" if (blk.get("shift") or "").upper().startswith("DAY") else "2nd"
        for d in blk.get("statusList") or []:
            out.append(row(d.get("date"), sh, d.get("state")))
    return out


EVERPORT_SIZES = ["20", "40", "40HC", "45", "40RF", "SPECIAL"]
EVERPORT_DRY = ["20", "40", "40HC", "45"]
SHIFT_ORDER = {"1st": 1, "2nd": 2, "3rd": 3}


def parse_everport_gate(tables, today):
    """ETSLink 'Gate Information / Hours': per week a table with a row of dates (11/30 ...) and
    rows '1st Shift' / '2nd Shift' holding hours (0700-1700) or CLOSED."""
    out, seen = [], set()
    for t in tables:
        grid = t["rows"] if isinstance(t, dict) else t
        dates = None
        for r in grid:
            if sum(bool(re.fullmatch(r"\d{1,2}/\d{1,2}", (c or "").strip())) for c in r) >= 3:
                dates = [infer_year(*map(int, c.strip().split("/")), today)
                         if re.fullmatch(r"\d{1,2}/\d{1,2}", (c or "").strip()) else None for c in r]
                continue
            m = re.match(r"^\s*(1st|2nd|3rd)\s+Shift", (r[0] if r else "") or "", re.I)
            if not (m and dates):
                continue
            for j, c in enumerate(r[1:], 1):
                d = dates[j] if j < len(dates) else None
                c = (c or "").strip()
                if not d or not c or (d, m[1].lower()) in seen:
                    continue
                seen.add((d, m[1].lower()))
                hm = re.fullmatch(r"(\d{4})\s*-\s*(\d{4})", c)
                x = row(d, m[1].lower(), "OPEN" if hm else c)
                if hm:
                    x["hours"] = f"{hm[1]}-{hm[2]}"
                    x["raw"] = c
                out.append(x)
    return out


def parse_everport(text, today, gate=None, days=7):
    """ETSLink 'Terminal Information' is a standing policy, not a grid: Evergreen empties are
    taken; other lines only when the line has on-hired the box, except the lines listed as
    'NOT Accepting On-Hire X (DRY) MTY's - Starting <shift> <date>'. Plus dated 'Empty Gate
    Restrictions'. Expanded here into rows for the next `days` days, 1st and 2nd shift."""
    stops = []   # (line_raw, start_date, start_shift, dry_only, sentence)
    for m in re.finditer(r"NOT\s+Accepting\s+On-Hire\s+([A-Z]{2,6})\s+(DRY\s+)?MTY\W*S?\s*[-\u2013]+\s*Starting\s+"
                         r"(1st|2nd|3rd)\s+shift\s+(\d{1,2})-(\d{1,2})-(\d{2,4})[^\n]*", text, re.I):
        y = int(m[6]); y += 2000 if y < 100 else 0
        try:
            start = dt.date(y, int(m[4]), int(m[5]))
        except ValueError:
            continue
        stops.append((m[1].upper(), start, m[3].lower(), bool(m[2]), m[0].strip()))
    limits = {}   # (date, shift) -> restriction text
    sec = section(text, "Empty Gate Restrictions", "Mandatory Appointments")
    for line in sec.splitlines()[1:]:
        m = re.match(r"^\s*([\d/,\s]+?)\s+(1st|2nd|3rd)\s+Shift\s*[-\u2013]\s*(.+)$", line.strip(), re.I)
        if not m:
            continue
        for md in re.findall(r"(\d{1,2})/(\d{1,2})", m[1]):
            d = infer_year(int(md[0]), int(md[1]), today)
            if d:
                limits[(d, m[2].lower())] = m[3].strip()
    gate = {(g["date"], g["shift"]): g for g in (gate or [])}
    out = []
    for i in range(days):
        day = today + dt.timedelta(days=i)
        for sh in ("1st", "2nd"):
            limit = limits.get((day.isoformat(), sh))
            g = gate.get((day.isoformat(), sh))
            for size in EVERPORT_SIZES:
                if g and g["status"] == "closed":
                    r = row(day.isoformat(), sh, "Gate closed (Everport gate hours)", "EMC", size)
                    r["status"] = "closed"
                elif limit:
                    status = "Empty gate restriction: " + limit
                    r = row(day.isoformat(), sh, status, "EMC", size)
                    r["status"] = "single" if "SINGLE" in limit.upper() else "other"
                else:
                    r = row(day.isoformat(), sh, "Open (Everport is Evergreen's terminal)", "EMC", size)
                    r["status"] = "open"
                out.append(r)
            for line_raw, start, start_sh, dry, sentence in stops:
                if (day, SHIFT_ORDER[sh]) < (start, SHIFT_ORDER[start_sh]):
                    continue
                for size in (EVERPORT_DRY if dry else EVERPORT_SIZES):
                    r = row(day.isoformat(), sh, sentence, line_raw, size)
                    r["status"] = "closed"
                    out.append(r)
    return out


DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]


def parse_tideworks_hours(text, tables, today, days=14):
    """Forecast 'Hours': 'Monday through Friday 7:00am - 5:00pm' lines plus two holiday tables
    ('Terminal Holidays (Terminal Closed)', 'ILWU Holidays (Terminal open upon request of
    Shipping Lines)'). Expanded into gate rows for the next `days` days."""
    def hhmm(h, m, ap):
        h = int(h) % 12 + (12 if ap.lower() == "pm" else 0)
        return f"{h:02d}{m}"
    regular = {}   # shift -> (set of weekday idx, hours)
    for m in re.finditer(r"(MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\s+through\s+"
                         r"(MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\s+(\d{1,2}):(\d{2})\s*(am|pm)\s*-\s*"
                         r"(\d{1,2}):(\d{2})\s*(am|pm)", text, re.I):
        a, b = DAYS.index(m[1].upper()), DAYS.index(m[2].upper())
        start = hhmm(m[3], m[4], m[5])
        sh = "1st" if int(start[:2]) < 15 else "2nd"
        regular[sh] = (set(range(a, b + 1)), f"{start}-{hhmm(m[6], m[7], m[8])}")
    holidays = {}   # date -> (status, text)
    for t in tables:
        kind = "closed" if "Terminal Closed" in t["before"] else "other" if "ILWU" in t["before"] else None
        if not kind:
            continue
        for r in t["rows"]:
            mm = re.match(r"^\s*([A-Za-z]+)\s+(\d{1,2})", r[0] if r else "")
            if mm and mm[1][:3].upper() in MONTHS:
                d = infer_year(MONTHS[mm[1][:3].upper()], int(mm[2]), today)
                holidays[d] = (kind, " ".join(x for x in r if x).strip())
    out = []
    if not regular:
        return out
    for i in range(days):
        day = today + dt.timedelta(days=i)
        hol = holidays.get(day.isoformat())
        for sh in ("1st", "2nd"):
            wk, hours = regular.get(sh, (set(), None))
            if hol and hol[0] == "closed":
                x = row(day.isoformat(), sh, "CLOSED"); x["raw"] = "Terminal holiday: " + hol[1]
            elif day.weekday() not in wk:
                x = row(day.isoformat(), sh, "CLOSED"); x["raw"] = "Outside regular hours (see the Weekend Gate Program)"
            elif hol:
                x = row(day.isoformat(), sh, "OPEN"); x["status"] = "other"
                x["raw"] = "ILWU holiday, open only if the lines ask: " + hol[1]
            else:
                x = row(day.isoformat(), sh, "OPEN"); x["hours"] = hours; x["raw"] = hours
            out.append(x)
    return out


def split_lines(label):
    """'CMA/ANL/APL' -> each line on its own row, when every part is a line code."""
    parts = [p.strip() for p in re.split(r"[/,&+]", label) if p.strip()]
    return parts if len(parts) > 1 and all(len(p) <= 4 for p in parts) else [label]


def parse_tideworks_empty(text, tables, today, gate, days=7):
    """Forecast 'EMPTY RECEIVING' article: one table SSL x 20DR/40DR/40DH/45DH/Specialty with
    OPEN/CLOSED (PCT, for a dated week 'EMPTY RECEIVING 11/23 to 11/29') or YES/NO (Pier A,
    undated standing table). Gate-closed shifts are shown closed."""
    grid = next((t["rows"] for t in tables if t["rows"] and (t["rows"][0][0] or "").strip().upper() in ("SSL", "SS LINE")), None)
    if not grid:
        return [], "no empty receiving table on the page"
    head = [(h or "").strip() for h in grid[0]]
    m = re.search(r"EMPTY RECEIVING\s+(\d{1,2}/\d{1,2})\s+(?:to|-|through)\s+(\d{1,2}/\d{1,2})", text, re.I)
    if m:
        a = dt.date.fromisoformat(infer_year(*map(int, m[1].split("/")), today))
        b = dt.date.fromisoformat(infer_year(*map(int, m[2].split("/")), today))
        dates = [a + dt.timedelta(days=i) for i in range((b - a).days + 1)]
        note = None
    else:
        dates = [today + dt.timedelta(days=i) for i in range(days)]
        note = "The terminal posts a standing table with no dates; shown for the next 7 days. Lines not listed are closed."
    gate = {(g["date"], g["shift"]): g for g in gate or []}
    out = []
    for r in grid[1:]:
        label = (r[0] or "").strip()
        if not label:
            continue
        for line_raw in split_lines(label):
            for j, size_raw in enumerate(head[1:], 1):
                if j >= len(r) or not norm_size(size_raw) in KNOWN_SIZES:
                    continue
                val = (r[j] or "").strip()
                for day in dates:
                    for sh in ("1st", "2nd"):
                        g = gate.get((day.isoformat(), sh))
                        if g and g["status"] == "closed":
                            x = row(day.isoformat(), sh, "CLOSED", line_raw, size_raw)
                            x["raw"] = f"{val} (gate closed: {g['raw']})"
                            out.append(x)
                            continue
                        mm = re.fullmatch(r"(\d{2})\s*R[HF]\s+ONLY", val, re.I)
                        if mm:   # 'Specialty: 40RH ONLY' = only 40' reefers
                            x = row(day.isoformat(), sh, "OPEN", line_raw, mm[1] + "RF")
                            x["raw"] = f"Specialty: {val}"
                            out.append(x)
                            x = row(day.isoformat(), sh, val, line_raw, size_raw)
                            x["status"] = "other"
                        else:
                            x = row(day.isoformat(), sh, val, line_raw, size_raw)
                        out.append(x)
    return out, note


def parse_apm_pdf(pdf_bytes, today):
    """APM's daily PDF: shipping-line names are rotated text down the left side, sizes in
    the next column, then YES/NO/YES-D per day and shift. Uses word positions."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    out = []
    for pg in doc:
        words = pg.get_text("words")   # x0, y0, x1, y1, text, block, line, word
        cx = lambda w: (w[0] + w[2]) / 2
        cy = lambda w: (w[1] + w[3]) / 2
        date_ws = [w for w in words if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", w[4])]
        shift_ws = [w for w in words if w[4] in ("1st", "2nd", "3rd")]
        if not date_ws or not shift_ws:
            continue
        # each shift header belongs to the nearest date header
        cols = []
        for s in shift_ws:
            d = min(date_ws, key=lambda w: abs(cx(w) - cx(s)))
            cols.append((cx(s), parse_date(d[4], today), s[4]))
        cols.sort()
        x_first = min(c[0] for c in cols) - 15
        header_y = max(w[3] for w in shift_ws)
        vals = [w for w in words if cy(w) > header_y and cx(w) > x_first
                and re.fullmatch(r"YES(-[DS])?|NO|N/A|TBA|CLOSED|OPEN", w[4])]
        # size labels: words between the line-name column and the first value column
        size_ws = [w for w in words if cy(w) > header_y and cx(w) < x_first and w[0] > 140]
        rows_y = sorted({round(cy(w)) for w in vals})
        # merge y's within 3pt
        bands = []
        for y in rows_y:
            if bands and y - bands[-1][-1] <= 3:
                bands[-1].append(y)
            else:
                bands.append([y])
        label_ws = [w for w in words if cy(w) > header_y and w[2] < 140 and not re.search(r"=|transactions|only|YES-", w[4])]
        size_rows = []
        for b in bands:
            yc = sum(b) / len(b)
            size = " ".join(w[4] for w in sorted([w for w in size_ws if abs(cy(w) - yc) <= 3.5], key=lambda w: w[0]))
            size_rows.append((yc, size))
        # group into blocks: a block starts at each "20'" row
        blocks, cur = [], []
        for yc, size in size_rows:
            if norm_size(size) == "20" and cur:
                blocks.append(cur); cur = []
            cur.append((yc, size))
        if cur:
            blocks.append(cur)
        for blk in blocks:
            y0, y1 = blk[0][0] - 4, blk[-1][0] + 4
            lab = [w for w in label_ws if y0 <= cy(w) <= y1]
            # rotated text reads bottom-to-top; columns left to right
            lab.sort(key=lambda w: (round(w[0] / 6), -w[1]))
            line_raw = " ".join(w[4] for w in lab).strip() or "?"
            for yc, size in blk:
                for w in vals:
                    if abs(cy(w) - yc) <= 3.5:
                        col = min(cols, key=lambda c: abs(c[0] - cx(w)))
                        out.append(row(col[1], col[2], w[4], line_raw, size))
    return out


# ── Capture ───────────────────────────────────────────────────────────────────

def pdf_date(v):
    """PDF date 'D:20261127063100-08'00'' -> ISO 8601 with offset, or None."""
    m = re.match(r"D:(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?(Z|[+-]\d{2}'?\d{2}'?)?", v or "")
    if not m:
        return None
    y, mo, d, h, mi, se, tz = m.groups()
    off = dt.timezone.utc
    if tz and tz != "Z":
        sign = -1 if tz[0] == "-" else 1
        hh, mm = int(tz[1:3]), int(tz.replace("'", "")[3:5] or 0)
        off = dt.timezone(sign * dt.timedelta(hours=hh, minutes=mm))
    return dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(se or 0), tzinfo=off).isoformat()


def pdf_meta(pdf):
    """What the terminal's own PDF says about itself: when it was made and by what."""
    m = pdf.metadata or {}
    out = {"created": pdf_date(m.get("creationDate")), "modified": pdf_date(m.get("modDate")),
           "author": m.get("author") or None, "creator": m.get("creator") or None,
           "producer": m.get("producer") or None, "title": m.get("title") or None,
           "pages": pdf.page_count}
    return {k: v for k, v in out.items() if v not in (None, "")}


def accept_cookies(page):
    for name in ("Accept All", "Allow all", "Accept all", "Accept"):
        try:
            page.get_by_role("button", name=name, exact=True).first.click(timeout=2500)
            page.wait_for_timeout(1500)
            return
        except Exception:
            pass
    # APM's cookie overlay is not a real button and intercepts clicks; just drop it.
    page.evaluate("document.getElementById('cookie-information-template-wrapper')?.remove()")


def section(text, start, end=None):
    i = text.find(start)
    if i < 0:
        return text
    j = text.find(end, i + len(start)) if end else -1
    return text[i:j if j > 0 else None]


def capture(ctx, src, today):
    """Returns dict with text, parsed, screenshot (bytes), document (bytes), document_url,
    image (bytes), hash_basis, http_status, parse_note."""
    page = ctx.new_page()
    res = {"document": None, "document_url": None, "image": None, "parse_note": None, "parsed": []}
    try:
        resp = page.goto(src["url"], wait_until="domcontentloaded", timeout=90000)
        res["http_status"] = resp.status if resp else None
        if resp and resp.status == 429:
            if "moment" in page.title().lower():
                raise RuntimeError("HTTP 429: the site's Cloudflare human check is blocking automated browsers; "
                                   "trying again in 2 hours")
            raise RuntimeError("HTTP 429: the terminal site is rate-limiting us; backing off for 2 hours")
        if resp and resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status} from the terminal site")
        if src["terminal"] == "APM":
            page.wait_for_timeout(6000)
        else:
            try:   # some pages keep a connection busy forever; idle is a nicety, not a requirement
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
        accept_cookies(page)
        key = src["key"]

        if key == "its_empty":
            page.wait_for_selector("table", timeout=30000)
            res["parsed"], res["parse_note"] = parse_its(page, today)
            text = page.evaluate("document.body.innerText")
            res["text"] = section(text, "Empty Receiving", "Contact Us")

        elif key == "yti_empty":
            page.wait_for_selector("iframe[src*='docs.google.com']", timeout=30000)
            frame = next(f for f in page.frames if "docs.google.com" in f.url)
            frame.wait_for_selector("table", timeout=30000)
            page.wait_for_timeout(1500)
            res["parsed"] = parse_yti_sheet(frame, today)
            res["text"] = frame.evaluate("document.body.innerText")
            res["document_url"] = frame.url

        elif key == "apm_empty":
            page.wait_for_selector("a[href*='daily-information']", timeout=60000)
            href = page.eval_on_selector("a[href*='daily-information']", "a => a.href")
            res["document_url"] = href
            r = ctx.request.get(href, timeout=60000)
            body = r.body()
            if body[:4] != b"%PDF":
                raise RuntimeError(f"APM schedule link did not return a PDF (HTTP {r.status})")
            res["document"] = body
            pdf = pymupdf.open(stream=body, filetype="pdf")
            # The PDF is vector (an Excel export), so it has no native pixel size. Render at
            # print resolution so the 6-pt text stays as sharp as the PDF. The original PDF
            # bytes are saved untouched alongside (document_path).
            pix = pdf[0].get_pixmap(dpi=IMAGE_DPI)
            pix.set_dpi(IMAGE_DPI, IMAGE_DPI)
            res["image"] = pix.tobytes("png")
            res["text"] = "\n".join(p.get_text() for p in pdf)
            res["document_meta"] = pdf_meta(pdf)
            res["parsed"] = parse_apm_pdf(body, today)

        elif key in ("trapac_empty", "lbct_empty"):
            page.wait_for_selector("table", timeout=30000)
            page.wait_for_timeout(1500)
            tables = page.evaluate(GRID_JS, page.locator("body").element_handle())
            res["parsed"] = parse_line_tables(tables, today)
            text = page.evaluate("document.body.innerText")
            res["text"] = (section(text, "EMPTY RETURNS", "Reminder,") if key == "trapac_empty"
                           else section(text, "Empty Restrictions\nProper", "Resources") )

        elif key == "tti_gate":
            text = page.evaluate("document.body.innerText")
            res["text"] = section(text, "Gate Schedule\n", "Contact Us\n") if "Weekly Gate Schedule" in text else text
            res["parsed"] = parse_tti_gate(text, today)

        elif key == "yti_gate":
            text = page.evaluate("document.body.innerText")
            res["text"] = section(text, "Today's Date", "Port of Los Angeles")
            res["parsed"] = parse_yti_gate(text, today)

        elif key == "apm_vessel":
            try:
                page.get_by_role("button", name="Search", exact=True).click(timeout=30000)
                page.wait_for_timeout(12000)
            except Exception as e:
                res["parse_note"] = f"Search button not clicked: {str(e).splitlines()[0][:120]}"
            if "Vessel Name" not in page.evaluate("document.body.innerText"):
                res["parse_note"] = res["parse_note"] or "APM's vessel search returned no table (screenshot only)"
            text = page.evaluate("document.body.innerText")
            res["text"] = section(text, "Track & Trace", "Create an Account")

        return finish(page, src, res)
    finally:
        page.close()


def tall_screenshot(page):
    """Portal apps scroll inside a panel, so a full-page shot stops at the window. Grow the
    window to the tallest scrolling element first."""
    h = page.evaluate("() => Math.max(document.body.scrollHeight, ...[...document.querySelectorAll('*')].map(e => e.scrollHeight))")
    page.set_viewport_size({"width": 1366, "height": max(900, min(int(h) + 80, 12000))})
    page.wait_for_timeout(800)
    shot = page.screenshot(full_page=True, type="jpeg", quality=70)
    page.set_viewport_size({"width": 1366, "height": 900})
    return shot


def fenix_open(page, slug, api):
    """Click through the Fenix menu (its session lives in the tab, so no direct page loads)."""
    link = page.locator(f'a[href$="/{slug}"]').first
    if not link.is_visible():
        page.get_by_text("FMS Terminal Schedule").first.click()
        page.wait_for_timeout(1000)
    with page.expect_response(lambda r: api in r.url, timeout=45000) as ri:
        link.click()
    return ri.value


def capture_portal(page, src, today):
    """Capture one login source on the already signed-in portal tab."""
    res = {"document": None, "document_url": None, "image": None, "parse_note": None, "parsed": []}
    key = src["key"]
    if key in ("fms_empty", "fms_gate"):
        slug = src["url"].rsplit("/", 1)[1]
        api = "fetchEmptyReceiveGateSchedule" if key == "fms_empty" else "fetchGateSchedule"
        r = fenix_open(page, slug, api)
        if r.status != 200:
            raise RuntimeError(f"Fenix schedule feed answered HTTP {r.status}")
        data = r.json()
        res["parsed"] = parse_fenix_empty(data) if key == "fms_empty" else parse_fenix_gate(data)
        res["document_url"] = r.url.split("?")[0]
        try:
            page.wait_for_selector("table", timeout=20000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        res["text"] = page.evaluate("() => (document.querySelector('mat-sidenav-content, .mat-drawer-content, main') || document.body).innerText")
        res["screenshot"] = tall_screenshot(page)

    elif key in ("ets_empty", "ets_gate"):
        frame = None
        for _ in range(40):
            frame = next((f for f in page.frames if "WANCP000.jsp" in f.url), None)
            if frame:
                break
            page.wait_for_timeout(500)
        if not frame:
            raise RuntimeError("ETSLink opened but the Terminal Information tab did not load")
        info = page.context.new_page()   # the tab's page on its own, so the screenshot shows all of it
        try:
            info.goto(frame.url, wait_until="domcontentloaded", timeout=60000)
            info.wait_for_timeout(2000)
            text = info.evaluate("document.body.innerText")
            if "Empty" not in text:
                raise RuntimeError("ETSLink Terminal Information page had no empty-return text")
            tables = info.evaluate(GRID_JS, info.locator("body").element_handle())
            res["screenshot"] = info.screenshot(full_page=True, type="jpeg", quality=70)
        finally:
            info.close()
        gate = parse_everport_gate(tables, today)
        if key == "ets_gate":
            res["text"] = section(text, "Gate Information", "Activity")
            res["parsed"] = gate
        else:
            res["text"] = section(text, "Important Information", "Break Bulk")
            res["parsed"] = parse_everport(text, today, gate)
            res["parse_note"] = ("Everport posts a standing policy, not a daily grid: Evergreen empties are taken "
                                 "(except when the gate is closed); other lines only if the line has on-hired the box, "
                                 "except the lines it says it is not accepting.")
        res["document_url"] = frame.url.split("?")[0]

    elif key in ("pct_empty", "pct_gate", "piera_empty", "piera_gate"):
        base = src["url"].split("home/")[0]
        hours_url = base + "home/default.do?method=hours"
        page.goto(hours_url, wait_until="domcontentloaded", timeout=60000)
        if page.locator("#j_username").count():
            raise RuntimeError("Forecast signed us out")
        page.wait_for_timeout(1000)
        htext = page.evaluate("document.body.innerText")
        gate = parse_tideworks_hours(htext, page.evaluate(GRID_JS, page.locator("body").element_handle()), today)
        if key.endswith("_gate"):
            res["parsed"] = gate
            res["text"] = section(htext, "Regular Business Hours", "Site Requirements")
            res["document_url"] = hours_url
        else:
            page.goto(base + "home/default.do", wait_until="domcontentloaded", timeout=60000)
            href = page.evaluate("() => ([...document.querySelectorAll('a')].find(a => a.innerText.trim().toUpperCase() === 'EMPTY RECEIVING') || {}).href")
            if not href:
                raise RuntimeError("Forecast has no EMPTY RECEIVING article any more")
            page.goto(href, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1000)
            text = page.evaluate("document.body.innerText")
            res["parsed"], res["parse_note"] = parse_tideworks_empty(
                text, page.evaluate(GRID_JS, page.locator("body").element_handle()), today, gate)
            res["text"] = section(text, "EMPTY RECEIVING", "Other Articles")
            res["document_url"] = href
        res["screenshot"] = page.screenshot(full_page=True, type="jpeg", quality=70)
    return finish(page, src, res)


def finish(page, src, res):
    if "screenshot" not in res:
        page.wait_for_timeout(800)
        res["screenshot"] = page.screenshot(full_page=True, type="jpeg", quality=70)
    if not res["parsed"] and src["kind"] != "vessel" and not res["parse_note"]:
        res["parse_note"] = "page captured but no schedule rows were recognised (layout may have changed)"
    basis = json.dumps(res["parsed"], sort_keys=True) if res["parsed"] else (res["text"] or "")
    if src["kind"] == "vessel" and not res["parsed"]:
        basis = "vessel-unparsed"   # no data to compare: keep one screenshot a day
    if res["document"]:
        basis += hashlib.sha256(res["document"]).hexdigest()
    res["hash"] = hashlib.sha256(basis.encode()).hexdigest()
    return res


def save_file(rel, data):
    p = ROOT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return rel


def store(conn, src, res, err, trigger, started, now):
    cur = conn.cursor()
    ms = int((time.time() - started) * 1000)
    cur.execute("""SELECT id, ok, content_hash, error, captured_at, last_seen_at FROM empty_captures
                    WHERE source = %s ORDER BY captured_at DESC LIMIT 1""", (src["key"],))
    last = cur.fetchone()
    same_day = last and last[5].astimezone(TZ).date() == now.date()
    if err:
        if last and not last[1] and last[3] == err:
            cur.execute("UPDATE empty_captures SET last_seen_at = now(), seen_count = seen_count + 1 WHERE id = %s", (last[0],))
        else:
            cur.execute("""INSERT INTO empty_captures (source, ok, error, trigger, page_url, duration_ms)
                           VALUES (%s, false, %s, %s, %s, %s)""", (src["key"], err, trigger, src["url"], ms))
        conn.commit()
        return "error"
    if last and last[1] and last[2] == res["hash"] and same_day:
        cur.execute("UPDATE empty_captures SET last_seen_at = now(), seen_count = seen_count + 1 WHERE id = %s", (last[0],))
        conn.commit()
        return "unchanged"
    stamp = now.strftime("%Y/%m/%d/") + src["key"] + now.strftime("-%H%M%S")
    shot = save_file(stamp + ".jpg", res["screenshot"])
    docp = save_file(stamp + ".pdf", res["document"]) if res.get("document") else None
    img = save_file(stamp + "-doc.png", res["image"]) if res.get("image") else None
    cur.execute(
        """INSERT INTO empty_captures (source, ok, trigger, page_url, document_url, content_hash, page_text,
                                       parsed, parse_note, screenshot_path, document_path, image_path, duration_ms,
                                       document_meta)
           VALUES (%s, true, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (src["key"], trigger, src["url"], res.get("document_url"), res["hash"], res.get("text"),
         psycopg2.extras.Json(res["parsed"]), res.get("parse_note"), shot, docp, img, ms,
         psycopg2.extras.Json(res["document_meta"]) if res.get("document_meta") else None))
    conn.commit()
    return "changed" if last and last[1] and last[2] != res["hash"] else "new"


def run_pass(keys=None, trigger="schedule"):
    now = dt.datetime.now(TZ)
    today = now.date()
    srcs = [s for s in SOURCES if not keys or s["key"] in keys]
    conn = psycopg2.connect(DB)
    if trigger == "schedule":
        # Be polite: after a 429 leave that site alone for two hours.
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT ON (source) source FROM empty_captures
                        WHERE NOT ok AND error LIKE '%%HTTP 429%%' AND last_seen_at > now() - interval '2 hours'
                          AND source = ANY(%s) ORDER BY source, captured_at DESC""", ([x["key"] for x in srcs],))
        resting = {r[0] for r in cur.fetchall()}
        cur.execute("""SELECT DISTINCT ON (source) source, ok FROM empty_captures ORDER BY source, captured_at DESC""")
        latest_ok = {r[0]: r[1] for r in cur.fetchall()}
        resting = {k for k in resting if not latest_ok.get(k, True)}
        for k in sorted(resting):
            log(f"{k:<11} skipped   (rate-limited recently)")
        srcs = [x for x in srcs if x["key"] not in resting]
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
            portal_ctx = {}   # login site -> signed-in tab shared by that site's sources this pass
            try:
                for src in srcs:
                    started = time.time()
                    res, err = None, None
                    if src.get("login"):
                        try:
                            res = capture_signed_in(browser, portal_ctx, conn, src, today)
                        except Exception as e:
                            err = f"{type(e).__name__}: {str(e).splitlines()[0][:300]}"
                            if isinstance(e, RuntimeError):
                                err = str(e).splitlines()[0][:300]
                    else:
                        ctx = browser.new_context(viewport={"width": 1366, "height": 900}, user_agent=UA,
                                                  locale="en-US", timezone_id="America/Los_Angeles")
                        try:
                            res = capture(ctx, src, today)
                        except Exception as e:
                            err = f"{type(e).__name__}: {str(e).splitlines()[0][:300]}"
                        finally:
                            ctx.close()
                    try:
                        outcome = store(conn, src, res, err, trigger, started, now)
                    except Exception:
                        conn.rollback()
                        outcome = "store failed: " + traceback.format_exc(limit=1).strip().splitlines()[-1]
                    log(f"{src['key']:<11} {outcome:<9} rows={len(res['parsed']) if res else 0}"
                        f" {time.time() - started:.1f}s {err or (res or {}).get('parse_note') or ''}")
            finally:
                for site, pg in portal_ctx.items():
                    try:
                        PORTAL_STATE[site] = pg.context.storage_state()   # memory only: lets the next pass reuse the session
                        pg.context.close()
                    except Exception:
                        pass
                browser.close()
    finally:
        conn.close()


# Cookies of each portal session, kept in this process only (never written to disk), so an
# hourly pass can usually reuse the session instead of signing dispatch's account in again.
PORTAL_STATE = {}


def capture_signed_in(browser, portal_pages, conn, src, today):
    """One signed-in tab per portal per pass, shared by that portal's sources."""
    site = src["login"]
    label = LOGIN_LABEL.get(site, site)
    page = portal_pages.get(site)
    if page is None:
        login = portals.get_login(conn, site)
        if not login:
            raise RuntimeError(f"No {label} login saved on the Terminal Logins page")
        ctx = portals.new_context(browser, UA, PORTAL_STATE.get(site))
        try:
            ok, msg, page = portals.sign_in(ctx, site, *login)
        except Exception as e:
            ok, msg, page = False, f"{type(e).__name__}: {str(e).splitlines()[0][:200]}", None
        msg = portals.scrub(msg, login)
        portals.record(conn, site, ok, msg)
        if not ok:
            ctx.close()
            raise RuntimeError(f"{label} sign-in failed: {msg}")
        portal_pages[site] = page
        log(f"{src['key']:<11} signed in to {label}")
    return capture_portal(page, src, today)


def pending_request(conn):
    cur = conn.cursor()
    cur.execute("""UPDATE empty_capture_requests SET started_at = now()
                    WHERE id = (SELECT id FROM empty_capture_requests WHERE started_at IS NULL
                                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id""")
    r = cur.fetchone()
    conn.commit()
    return r[0] if r else None


def loop():
    log(f"tms-empties: every {EVERY_MIN} min between {HOURS[0]}:00 and {HOURS[1]}:59 {TZ}; captures in {ROOT}")
    # Resume the schedule instead of running a pass on every restart (restarts while
    # debugging were what got ITS to rate-limit us).
    last_slot = None
    try:
        conn = psycopg2.connect(DB)
        try:
            cur = conn.cursor()
            cur.execute("SELECT max(last_seen_at) FROM empty_captures WHERE trigger = 'schedule'")
            t = cur.fetchone()[0]
        finally:
            conn.close()
        if t:
            t = t.astimezone(TZ)
            last_slot = (t.date(), (t.hour * 60 + t.minute) // EVERY_MIN)
    except Exception:
        log("couldn't read the last pass time; running one now")
    while True:
        try:
            conn = psycopg2.connect(DB)
            try:
                tests = portals.pending_tests(conn)
                if tests:
                    portals.run_tests(conn, tests, UA, log)
                req = pending_request(conn)
                if req:
                    log(f"manual capture #{req}")
                    run_pass(trigger="manual")
                    conn.cursor().execute("UPDATE empty_capture_requests SET done_at = now() WHERE id = %s", (req,))
                    conn.commit()
            finally:
                conn.close()
            now = dt.datetime.now(TZ)
            slot = (now.date(), (now.hour * 60 + now.minute) // EVERY_MIN)
            if HOURS[0] <= now.hour <= HOURS[1] and slot != last_slot:
                last_slot = slot
                run_pass()
        except Exception:
            log("pass failed:\n" + traceback.format_exc())
        time.sleep(30)


if __name__ == "__main__":
    if "--loop" in sys.argv:
        loop()
    else:
        run_pass([a for a in sys.argv[1:] if not a.startswith("--")] or None,
                 trigger="manual" if "--manual" in sys.argv else "schedule")
