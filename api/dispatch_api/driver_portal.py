"""Driver-facing dispatch endpoints (Supabase JWT via the LASIE backend proxy)."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from dispatch_api.container_info import attach_container_info, enrich_stops, fetch_board
from dispatch_api.driver_auth import get_driver
from dispatch_api.helpers import audit, fetch_moves
from shared.auth import get_db

router = APIRouter(tags=["driver-dispatch"])

DOCS_DIR = Path(os.getenv("DISPATCH_DOCS_DIR", "/data/dispatch-docs"))
MAX_UPLOAD = 15 * 1024 * 1024
STATUS_ORDER = ["pending", "en_route", "arrived", "done"]


def stage_for(doc_type: str, move_type: str) -> str:
    """Lifecycle stage a driver's document evidences. Mirrors migration 003's backfill."""
    if doc_type == "pod":
        return "delivery"
    if doc_type == "eir" and move_type == "pre_pull":
        return "outgate"
    if doc_type == "eir" and move_type == "return":
        return "ingate"
    return "other"


class StatusBody(BaseModel):
    status: str


@router.get("/driver/moves")
def driver_moves(date: Optional[str] = None, days: int = 3,
                 driver: dict = Depends(get_driver)):
    """The authenticated driver's moves for [date, date+days), default today."""
    tz = ZoneInfo(os.getenv("LASIE_TZ", "America/Los_Angeles"))
    if date:
        try:
            start = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    else:
        start = datetime.now(timezone.utc).astimezone(tz).date()
    days = max(1, min(days, 14))
    # Work that is still assigned or in progress never falls out of the default view.
    # The window alone meant a load the driver started yesterday disappeared at midnight,
    # and an older unstarted one was never visible at all -- the app just said "no work
    # assigned". An explicitly requested date range is still honoured exactly.
    live_escape = "" if date else " OR m.status IN ('assigned', 'in_progress')"
    conn = get_db()
    try:
        moves = fetch_moves(
            conn.cursor(), driver["tenant_id"],
            " AND m.driver_id = %s AND m.status != 'canceled'"
            f" AND (m.move_date >= %s AND m.move_date < %s{live_escape})",
            (driver["driver_id"], start, start + timedelta(days=days)),
        )
    finally:
        conn.close()
    # Gate detail (appointment window, PIN, size, gate code) lives on the broker sheet,
    # not in tms_main — join it on here so the app gets one object per move.
    attach_container_info(moves)
    enrich_stops(moves)
    return {"moves": moves, "driver_name": driver["name"]}


@router.post("/driver/stops/{stop_id}/status")
def update_stop_status(stop_id: str, body: StatusBody, driver: dict = Depends(get_driver)):
    if body.status not in STATUS_ORDER:
        raise HTTPException(status_code=422,
                            detail="status must be one of pending/en_route/arrived/done")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT s.status, s.doc_required, s.move_id, m.status
            FROM move_stops s JOIN moves m ON m.id = s.move_id
            WHERE s.id = %s AND m.driver_id = %s AND m.tenant_id = %s
            """,
            (stop_id, driver["driver_id"], driver["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Stop not found")
        cur_status, doc_required, move_id, move_status = row[0], row[1], str(row[2]), row[3]
        if move_status == "canceled":
            raise HTTPException(status_code=409, detail="This move was canceled")
        if cur_status in ("done", "skipped"):
            raise HTTPException(status_code=409, detail="Stop is already completed")
        if STATUS_ORDER.index(body.status) <= STATUS_ORDER.index(cur_status):
            raise HTTPException(status_code=409,
                                detail=f"Cannot move from '{cur_status}' back to '{body.status}'")
        if body.status == "done" and doc_required != "none":
            cur.execute("SELECT 1 FROM move_documents WHERE stop_id = %s AND doc_type = %s LIMIT 1",
                        (stop_id, doc_required))
            if not cur.fetchone():
                raise HTTPException(
                    status_code=422,
                    detail=f"Upload the {doc_required.upper()} photo before completing this stop",
                )
        cur.execute("UPDATE move_stops SET status = %s, status_updated_at = now() WHERE id = %s",
                    (body.status, stop_id))
        # Making progress implicitly ends a pause — otherwise dispatch would watch a
        # "paused" move tick through its stops.
        cur.execute("UPDATE moves SET paused_at = NULL, pause_reason = NULL "
                    "WHERE id = %s AND paused_at IS NOT NULL", (move_id,))
        cur.execute("SELECT status FROM move_stops WHERE move_id = %s", (move_id,))
        stop_statuses = [r[0] for r in cur.fetchall()]
        new_move_status = move_status
        if all(s in ("done", "skipped") for s in stop_statuses):
            new_move_status = "completed"
        elif move_status == "assigned":
            new_move_status = "in_progress"
        if new_move_status != move_status:
            cur.execute("UPDATE moves SET status = %s WHERE id = %s", (new_move_status, move_id))
        audit(conn, driver["tenant_id"], None, "driver_stop_status", "move_stops", stop_id,
              {"driver_id": driver["driver_id"], "status": body.status})
        conn.commit()
    finally:
        conn.close()
    return {"id": stop_id, "status": body.status,
            "move_id": move_id, "move_status": new_move_status}


@router.post("/driver/stops/{stop_id}/documents")
async def upload_stop_document(stop_id: str, file: UploadFile = File(...),
                               doc_type: str = Form("photo"),
                               driver: dict = Depends(get_driver)):
    if doc_type not in ("pod", "eir", "photo"):
        raise HTTPException(status_code=422, detail="doc_type must be pod, eir or photo")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="File too large (max 15 MB)")
    ctype = (file.content_type or "image/jpeg").lower()
    if ctype not in ("image/jpeg", "image/png"):
        raise HTTPException(status_code=422, detail="Only JPEG or PNG images are accepted")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT s.move_id, m.move_type, m.container_number
              FROM move_stops s JOIN moves m ON m.id = s.move_id
            WHERE s.id = %s AND m.driver_id = %s AND m.tenant_id = %s
            """,
            (stop_id, driver["driver_id"], driver["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Stop not found")
        move_id = str(row[0])
        # Stamp the container + lifecycle stage so the dispatch board can show this
        # alongside any scan a dispatcher files for the same stage (migration 003).
        container_number = (row[2] or "").strip().upper() or None
        stage = stage_for(doc_type, row[1])
        ext = ".png" if ctype == "image/png" else ".jpg"
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        dest = DOCS_DIR / driver["tenant_id"] / move_id / f"{stop_id}-{ts}{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        cur.execute(
            """
            INSERT INTO move_documents (tenant_id, move_id, stop_id, doc_type, file_path,
                                        content_type, file_size, uploaded_by_driver,
                                        container_number, stage)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id, created_at
            """,
            (driver["tenant_id"], move_id, stop_id, doc_type, str(dest),
             ctype, len(content), driver["driver_id"], container_number, stage),
        )
        doc = cur.fetchone()
        audit(conn, driver["tenant_id"], None, "driver_upload_document",
              "move_documents", str(doc[0]),
              {"driver_id": driver["driver_id"], "doc_type": doc_type,
               "container_number": container_number, "stage": stage})
        conn.commit()
    finally:
        conn.close()
    return {"id": str(doc[0]), "doc_type": doc_type, "content_type": ctype,
            "file_size": len(content), "created_at": str(doc[1])}


@router.get("/driver/board")
def driver_board(limit: int = 60, driver: dict = Depends(get_driver)):
    """The container board a driver is allowed to see — no rates, no invoicing.

    Exists so the in-app assistant can answer questions about containers that aren't
    on this driver's own moves yet ("has my next one discharged?").
    """
    return {"containers": fetch_board(limit)}


class PauseBody(BaseModel):
    reason: Optional[str] = None


def _own_move(cur, move_id: str, driver: dict):
    cur.execute(
        "SELECT status, paused_at FROM moves WHERE id = %s AND driver_id = %s AND tenant_id = %s",
        (move_id, driver["driver_id"], driver["tenant_id"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Move not found")
    if row[0] in ("completed", "canceled"):
        raise HTTPException(status_code=409, detail=f"This move is already {row[0]}")
    return row


@router.post("/driver/moves/{move_id}/pause")
def pause_move(move_id: str, body: PauseBody, driver: dict = Depends(get_driver)):
    """Driver is standing down on this load for now — break, waiting, blocked."""
    conn = get_db()
    try:
        cur = conn.cursor()
        _own_move(cur, move_id, driver)
        reason = (body.reason or "").strip() or None
        cur.execute(
            "UPDATE moves SET paused_at = now(), pause_reason = %s WHERE id = %s",
            (reason, move_id),
        )
        audit(conn, driver["tenant_id"], None, "driver_pause_move", "moves", move_id,
              {"driver_id": driver["driver_id"], "reason": reason})
        conn.commit()
    finally:
        conn.close()
    return {"paused": True, "id": move_id, "reason": (body.reason or "").strip() or None}


@router.post("/driver/moves/{move_id}/resume")
def resume_move(move_id: str, driver: dict = Depends(get_driver)):
    conn = get_db()
    try:
        cur = conn.cursor()
        _own_move(cur, move_id, driver)
        cur.execute("UPDATE moves SET paused_at = NULL, pause_reason = NULL WHERE id = %s",
                    (move_id,))
        audit(conn, driver["tenant_id"], None, "driver_resume_move", "moves", move_id,
              {"driver_id": driver["driver_id"]})
        conn.commit()
    finally:
        conn.close()
    return {"paused": False, "id": move_id}


class HelpBody(BaseModel):
    message: str
    move_id: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    accuracy: Optional[float] = None


@router.post("/driver/help")
def request_help(body: HelpBody, driver: dict = Depends(get_driver)):
    """Driver is asking dispatch for help, with a short message and where they are."""
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(status_code=422, detail="Write a short message first")
    if len(message) > 1000:
        raise HTTPException(status_code=422, detail="Message is too long (max 1000 characters)")

    lat, lng, accuracy = body.lat, body.lng, body.accuracy
    conn = get_db()
    try:
        cur = conn.cursor()
        if body.move_id:
            cur.execute("SELECT 1 FROM moves WHERE id = %s AND driver_id = %s AND tenant_id = %s",
                        (body.move_id, driver["driver_id"], driver["tenant_id"]))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Move not found")
        # The phone may not have a fix yet (permission denied, indoors). Fall back to the
        # last position it reported, so dispatch still gets a pin instead of nothing.
        if lat is None or lng is None:
            cur.execute(
                "SELECT lat, lng, accuracy FROM driver_locations WHERE driver_id = %s "
                "ORDER BY recorded_at DESC LIMIT 1",
                (driver["driver_id"],),
            )
            last = cur.fetchone()
            if last:
                lat, lng, accuracy = last[0], last[1], last[2]
        cur.execute(
            """
            INSERT INTO help_requests (tenant_id, driver_id, move_id, message, lat, lng, accuracy)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id, created_at
            """,
            (driver["tenant_id"], driver["driver_id"], body.move_id, message, lat, lng, accuracy),
        )
        row = cur.fetchone()
        audit(conn, driver["tenant_id"], None, "driver_request_help",
              "help_requests", str(row[0]),
              {"driver_id": driver["driver_id"], "move_id": body.move_id,
               "has_location": lat is not None})
        conn.commit()
    finally:
        conn.close()
    return {"id": str(row[0]), "created_at": str(row[1]), "message": message,
            "has_location": lat is not None}


class LocationBody(BaseModel):
    lat: float
    lng: float
    accuracy: Optional[float] = None
    speed: Optional[float] = None
    heading: Optional[float] = None


@router.post("/driver/location")
def post_driver_location(body: LocationBody, driver: dict = Depends(get_driver)):
    """Record the authenticated driver's current position, and check it against the
    geofences. Returns any crossing so the app can offer to mark the stop arrived."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO driver_locations
                (tenant_id, driver_id, lat, lng, accuracy, speed, heading)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (driver["tenant_id"], driver["driver_id"], body.lat, body.lng,
             body.accuracy, body.speed, body.heading),
        )
        conn.commit()
        # Never let a geofencing fault cost us the fix -- the position is the point of
        # this endpoint, arrival detection is a bonus on top of it.
        try:
            from dispatch_api.geofencing import evaluate_position
            events = evaluate_position(conn, driver["tenant_id"], driver["driver_id"],
                                       body.lat, body.lng, body.accuracy)
        except Exception:
            logging.exception("geofence evaluation failed for driver %s", driver["driver_id"])
            events = []
    finally:
        conn.close()
    return {"ok": True, "geofence_events": events}
