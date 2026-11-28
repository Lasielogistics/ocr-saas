"""Empty receiving: terminal schedule captures for per diem / demurrage disputes.

Data comes from the tms-empties service (empties/capture.py), which screenshots and parses
each terminal's posted empty-receiving and gate schedules into empty_captures (migration 023).

Endpoints (any signed-in user, like suggestions):
  GET  /empties/overview?date=        each source's schedule for a date, as posted
  GET  /empties/history?source=&date= every version of a source that covered that date
  GET  /empties/lookup?line=&size=&date_from=&date_to=   dispute evidence for one line/size
  GET  /empties/captures/{id}/file/{screenshot|document|image}
  POST /empties/capture-now           ask the service for an immediate pass
  GET  /empties/status                service health: last check per source, pending request
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from dispatch_api.helpers import audit
from shared.auth import get_db
from suggestions_api.suggestions import get_user

router = APIRouter(tags=["empties"])

ROOT = Path(os.getenv("DISPATCH_DOCS_DIR", "/data/dispatch-docs")) / "empty-receiving"
TZ = ZoneInfo("America/Los_Angeles")

# Mirrors capture.py SOURCES (that service owns the URLs; this is for labels/order).
SOURCES = [
    {"key": "apm_empty",  "terminal": "APM", "name": "APM Terminals Pier 400", "kind": "empty"},
    {"key": "its_empty",  "terminal": "ITS", "name": "ITS Long Beach",         "kind": "empty"},
    {"key": "yti_empty",  "terminal": "YTI", "name": "Yusen Terminals",        "kind": "empty"},
    {"key": "trapac_empty", "terminal": "TRAPAC", "name": "TraPac Los Angeles", "kind": "empty"},
    {"key": "lbct_empty", "terminal": "LBCT", "name": "Long Beach Container Terminal", "kind": "empty"},
    {"key": "tti_gate",   "terminal": "TTI", "name": "Total Terminals",        "kind": "gate"},
    {"key": "yti_gate",   "terminal": "YTI", "name": "Yusen Terminals",        "kind": "gate"},
    {"key": "apm_vessel", "terminal": "APM", "name": "APM Terminals Pier 400", "kind": "vessel"},
    # Behind a login (Terminal Logins page)
    {"key": "fms_empty",  "terminal": "FMS", "name": "Fenix Marine Services (Fenix portal)", "kind": "empty"},
    {"key": "fms_gate",   "terminal": "FMS", "name": "Fenix Marine Services (Fenix portal)", "kind": "gate"},
    {"key": "ets_empty",  "terminal": "EVERPORT", "name": "Everport Terminal Services (ETSLink)", "kind": "empty"},
    {"key": "ets_gate",   "terminal": "EVERPORT", "name": "Everport Terminal Services (ETSLink)", "kind": "gate"},
    {"key": "pct_empty",  "terminal": "PCT", "name": "Pacific Container Terminal (Forecast)", "kind": "empty"},
    {"key": "pct_gate",   "terminal": "PCT", "name": "Pacific Container Terminal (Forecast)", "kind": "gate"},
    {"key": "piera_empty", "terminal": "PIERA", "name": "SSA Pier A (Forecast)", "kind": "empty"},
    {"key": "piera_gate", "terminal": "PIERA", "name": "SSA Pier A (Forecast)", "kind": "gate"},
]
BY_KEY = {s["key"]: s for s in SOURCES}

# The terminals dispatch cares about, in the order they want them across the chart.
# `empty` is the capture source for its empty-receiving schedule (None: not captured yet,
# `why` says what is missing); `gate` the gate-hours source if any.
TERMINALS = [
    {"code": "APM",     "label": "APM",     "name": "APM Terminals Pier 400",        "empty": "apm_empty"},
    {"code": "FMS",     "label": "FMS",     "name": "Fenix Marine Services",         "empty": "fms_empty", "gate": "fms_gate"},
    {"code": "EVERPORT", "label": "Everport", "name": "Everport Terminal Services",   "empty": "ets_empty", "gate": "ets_gate"},
    {"code": "PCT",     "label": "PCT",     "name": "Pacific Container Terminal",    "empty": "pct_empty", "gate": "pct_gate"},
    {"code": "PIERA",   "label": "Pier A",  "name": "SSA Pier A",                    "empty": "piera_empty", "gate": "piera_gate"},
    {"code": "TRAPAC",  "label": "TraPac",  "name": "TraPac Los Angeles",            "empty": "trapac_empty"},
    {"code": "WBCT",    "label": "WBCT",    "name": "West Basin Container Terminal", "empty": None,
     "why": "Ports America TOS portal (login needed)."},
    {"code": "YTI",     "label": "YTI",     "name": "Yusen Terminals",               "empty": "yti_empty", "gate": "yti_gate"},
    {"code": "TTI",     "label": "TTI",     "name": "Total Terminals International", "empty": None, "gate": "tti_gate",
     "why": "TTI publishes gate hours but no empty-receiving schedule on its website."},
    {"code": "LBCT",    "label": "LBCT",    "name": "Long Beach Container Terminal", "empty": "lbct_empty"},
    {"code": "MATSON",  "label": "Matson",  "name": "Matson (SSAT Pier C)",          "empty": None,
     "why": "No public empty schedule found (SSA / Matson portal)."},
    {"code": "ITS",     "label": "ITS",     "name": "ITS Long Beach",                "empty": "its_empty"},
]


def _iso(v):
    return v.isoformat() if v else None


def _day(s: Optional[str]) -> dt.date:
    if not s:
        return dt.datetime.now(TZ).date()
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")


def _end_of(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), TZ)


def _cap(r) -> dict:
    """r = id, source, captured_at, last_seen_at, seen_count, trigger, page_url, document_url,
           parse_note, screenshot_path, document_path, image_path, document_meta"""
    return {"id": r[0], "source": r[1], "captured_at": _iso(r[2]), "last_seen_at": _iso(r[3]),
            "seen_count": r[4], "trigger": r[5], "page_url": r[6], "document_url": r[7],
            "parse_note": r[8], "has_screenshot": bool(r[9]), "has_document": bool(r[10]),
            "has_image": bool(r[11]),
            # When the terminal itself made the document (PDF metadata), not when we captured it.
            "document_created": (r[12] or {}).get("created"),
            "document_modified": (r[12] or {}).get("modified"),
            "document_program": (r[12] or {}).get("creator")}


CAP_COLS = ("c.id, c.source, c.captured_at, c.last_seen_at, c.seen_count, c.trigger, c.page_url, "
            "c.document_url, c.parse_note, c.screenshot_path, c.document_path, c.image_path, c.document_meta")


@router.get("/empties/overview")
def overview(date: Optional[str] = None, user: dict = Depends(get_user)):
    """For each source: the version that was posted for `date`. That is the last capture made
    before the end of that day which covers it (so a past date shows what the terminal said at
    the time, not a later revision); for future dates simply the latest."""
    day = _day(date)
    conn = get_db()
    try:
        cur = conn.cursor()
        out = []
        for s in SOURCES:
            cur.execute(
                f"""SELECT {CAP_COLS},
                           (SELECT jsonb_agg(r) FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s)
                      FROM empty_captures c
                     WHERE c.source = %s AND c.ok
                       AND (c.captured_at < %s OR NOT EXISTS (
                             SELECT 1 FROM empty_captures e WHERE e.source = c.source AND e.ok AND e.captured_at < %s))
                       AND (%s = 'vessel' OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s))
                     ORDER BY c.captured_at DESC LIMIT 1""",
                (day.isoformat(), s["key"], _end_of(day), _end_of(day), s["kind"], day.isoformat()))
            r = cur.fetchone()
            cur.execute("""SELECT ok, error, captured_at, last_seen_at FROM empty_captures
                            WHERE source = %s ORDER BY captured_at DESC LIMIT 1""", (s["key"],))
            last = cur.fetchone()
            out.append({**s,
                        "capture": _cap(r[:13]) if r else None,
                        "rows": (r[13] or []) if r else [],
                        "latest_error": (last[1] if last and not last[0] else None),
                        "last_checked": _iso(max(last[2], last[3])) if last else None})
    finally:
        conn.close()
    return {"date": day.isoformat(), "sources": out, "terminals": TERMINALS}


@router.get("/empties/history")
def history(source: str, date: Optional[str] = None, user: dict = Depends(get_user)):
    """Every captured version of a source that mentions `date`, oldest first, with its rows for that date."""
    if source not in BY_KEY:
        raise HTTPException(status_code=404, detail="Unknown source")
    day = _day(date)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT {CAP_COLS},
                       (SELECT jsonb_agg(r) FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s)
                  FROM empty_captures c
                 WHERE c.source = %s AND c.ok
                   AND (%s = 'vessel' AND c.captured_at >= %s AND c.captured_at < %s
                        OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s))
                 ORDER BY c.captured_at""",
            (day.isoformat(), source, BY_KEY[source]["kind"],
             _end_of(day) - dt.timedelta(days=1), _end_of(day), day.isoformat()))
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"source": BY_KEY[source], "date": day.isoformat(),
            "versions": [{**_cap(r[:13]), "rows": r[13] or []} for r in rows]}


@router.get("/empties/lookup")
def lookup(line: str, size: Optional[str] = None, date_from: Optional[str] = None,
           date_to: Optional[str] = None, user: dict = Depends(get_user)):
    """Dispute evidence: for each day in the range and each terminal, what was posted for this
    line (and size) on that day, from the last capture taken before the day ended."""
    d0, d1 = _day(date_from), _day(date_to or date_from)
    if d1 < d0:
        d0, d1 = d1, d0
    if (d1 - d0).days > 62:
        raise HTTPException(status_code=422, detail="Pick at most 62 days")
    line_u = line.strip().upper()
    size_u = (size or "").strip().upper() or None
    days = []
    conn = get_db()
    try:
        cur = conn.cursor()
        d = d0
        while d <= d1:
            entry = {"date": d.isoformat(), "terminals": []}
            for s in SOURCES:
                if s["kind"] == "vessel":
                    continue
                cur.execute(
                    f"""SELECT {CAP_COLS},
                               (SELECT jsonb_agg(r) FROM jsonb_array_elements(c.parsed) r
                                 WHERE r->>'date' = %s
                                   AND (%s = 'gate' OR (r->>'line' = %s AND (%s::text IS NULL OR r->>'size' = %s))))
                          FROM empty_captures c
                         WHERE c.source = %s AND c.ok AND c.captured_at < %s
                           AND EXISTS (SELECT 1 FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s)
                         ORDER BY c.captured_at DESC LIMIT 1""",
                    (d.isoformat(), s["kind"], line_u, size_u, size_u, s["key"], _end_of(d), d.isoformat()))
                r = cur.fetchone()
                late = False
                if not r:
                    # Nothing captured before the day ended: fall back to the earliest later
                    # capture that still lists the day, flagged so nobody mistakes it for
                    # same-day evidence.
                    cur.execute(
                        f"""SELECT {CAP_COLS},
                                   (SELECT jsonb_agg(r) FROM jsonb_array_elements(c.parsed) r
                                     WHERE r->>'date' = %s
                                       AND (%s = 'gate' OR (r->>'line' = %s AND (%s::text IS NULL OR r->>'size' = %s))))
                              FROM empty_captures c
                             WHERE c.source = %s AND c.ok
                               AND EXISTS (SELECT 1 FROM jsonb_array_elements(c.parsed) r WHERE r->>'date' = %s)
                             ORDER BY c.captured_at LIMIT 1""",
                        (d.isoformat(), s["kind"], line_u, size_u, size_u, s["key"], d.isoformat()))
                    r = cur.fetchone()
                    late = bool(r)
                if r:
                    entry["terminals"].append({**s, "capture": _cap(r[:13]), "rows": r[13] or [], "captured_after_day": late})
            days.append(entry)
            d += dt.timedelta(days=1)
    finally:
        conn.close()
    return {"line": line_u, "size": size_u, "date_from": d0.isoformat(), "date_to": d1.isoformat(), "days": days}


@router.get("/empties/captures/{capture_id}/file/{kind}")
def capture_file(capture_id: int, kind: str, user: dict = Depends(get_user)):
    col = {"screenshot": "screenshot_path", "document": "document_path", "image": "image_path"}.get(kind)
    if not col:
        raise HTTPException(status_code=404, detail="Unknown file kind")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT {col}, source, captured_at, document_url FROM empty_captures WHERE id = %s", (capture_id,))
        r = cur.fetchone()
    finally:
        conn.close()
    if not r or not r[0]:
        raise HTTPException(status_code=404, detail="File not found")
    path = (ROOT / r[0]).resolve()
    if ROOT.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    media = {".jpg": "image/jpeg", ".png": "image/png", ".pdf": "application/pdf"}.get(path.suffix, "application/octet-stream")
    stamp = r[2].astimezone(TZ).strftime("%Y-%m-%d_%H%M")
    name = f"{r[1]}_{stamp}{path.suffix}"
    if kind in ("document", "image") and r[3]:
        # Keep the terminal's own file name (e.g. mt1127-A.pdf / mt1127-A.png), prefixed with
        # when we captured it.
        orig = os.path.basename(r[3].split("?")[0])
        if orig and "." in orig:
            name = f"{stamp}_{os.path.splitext(orig)[0]}{path.suffix}"
    return FileResponse(path, media_type=media, filename=name,
                        content_disposition_type="inline", headers={"Cache-Control": "private, max-age=86400"})


@router.post("/empties/capture-now")
def capture_now(user: dict = Depends(get_user)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM empty_capture_requests WHERE done_at IS NULL ORDER BY id LIMIT 1")
        r = cur.fetchone()
        if r:
            return {"request_id": r[0], "already_pending": True}
        cur.execute("INSERT INTO empty_capture_requests (requested_by) VALUES (%s) RETURNING id", (user["sub"],))
        rid = cur.fetchone()[0]
        audit(conn, user["tenant_id"], user["sub"], "empties_capture_now", "empty_capture_requests", None, {"request_id": rid})
        conn.commit()
    finally:
        conn.close()
    return {"request_id": rid, "already_pending": False}


@router.get("/empties/status")
def status(user: dict = Depends(get_user)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT ON (source) source, ok, error, greatest(captured_at, last_seen_at)
                         FROM empty_captures ORDER BY source, captured_at DESC""")
        last = {r[0]: {"ok": r[1], "error": r[2], "checked_at": _iso(r[3])} for r in cur.fetchall()}
        cur.execute("""SELECT id, requested_at, started_at FROM empty_capture_requests
                        WHERE done_at IS NULL ORDER BY id LIMIT 1""")
        p = cur.fetchone()
    finally:
        conn.close()
    return {"sources": last, "pending": {"id": p[0], "requested_at": _iso(p[1]), "started_at": _iso(p[2])} if p else None}
