"""Dispatcher-facing move CRUD (TMS JWT auth)."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from dispatch_api.helpers import audit, fetch_moves
from shared.auth import decode_token, get_db, require_permission

router = APIRouter(tags=["dispatch"])

STOP_TYPES = ("yard", "port", "customer", "other")
DOC_TYPES = ("none", "pod", "eir")
MOVE_TYPES = ("pre_pull", "delivery", "return", "chassis_return", "custom")


# ── Auth dependencies (same pattern as settlements_api/drivers.py) ──

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_dispatch_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "dispatch", "read"):
        raise HTTPException(status_code=403, detail="Dispatch: read access denied")
    return user


def require_dispatch_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "dispatch", "write"):
        raise HTTPException(status_code=403, detail="Dispatch: write access denied")
    return user


def require_dispatch_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "dispatch", "delete"):
        raise HTTPException(status_code=403, detail="Dispatch: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class StopCreate(BaseModel):
    seq: int
    stop_type: str
    action: str
    location_name: str
    address: Optional[str] = None
    instructions: Optional[str] = None
    doc_required: str = "none"


class MoveCreate(BaseModel):
    driver_id: str
    move_date: str  # YYYY-MM-DD
    move_type: str = "custom"
    container_number: Optional[str] = None
    chassis_number: Optional[str] = None
    reference: Optional[str] = None
    customer_name: Optional[str] = None
    notes: Optional[str] = None
    sort_order: int = 0
    stops: List[StopCreate]


class MoveUpdate(BaseModel):
    driver_id: Optional[str] = None
    move_date: Optional[str] = None
    move_type: Optional[str] = None
    container_number: Optional[str] = None
    chassis_number: Optional[str] = None
    reference: Optional[str] = None
    customer_name: Optional[str] = None
    notes: Optional[str] = None
    sort_order: Optional[int] = None
    stops: Optional[List[StopCreate]] = None


def _validate_stops(stops: List[StopCreate]) -> None:
    if not stops:
        raise HTTPException(status_code=422, detail="A move needs at least one stop")
    for s in stops:
        if s.stop_type not in STOP_TYPES:
            raise HTTPException(status_code=422, detail=f"Invalid stop_type '{s.stop_type}'")
        if s.doc_required not in DOC_TYPES:
            raise HTTPException(status_code=422, detail=f"Invalid doc_required '{s.doc_required}'")
        if not s.action.strip() or not s.location_name.strip():
            raise HTTPException(status_code=422, detail="Stops need action and location_name")
    if len({s.seq for s in stops}) != len(stops):
        raise HTTPException(status_code=422, detail="Duplicate stop seq values")


def _insert_stops(cur, tenant_id: str, move_id: str, stops: List[StopCreate]) -> None:
    cur.executemany(
        """
        INSERT INTO move_stops (tenant_id, move_id, seq, stop_type, action,
                                location_name, address, instructions, doc_required)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        [(tenant_id, move_id, s.seq, s.stop_type, s.action.strip(),
          s.location_name.strip(), s.address, s.instructions, s.doc_required)
         for s in stops],
    )


def _get_move(cur, tenant_id: str, move_id: str) -> dict:
    moves = fetch_moves(cur, tenant_id, " AND m.id = %s", (move_id,))
    if not moves:
        raise HTTPException(status_code=404, detail="Move not found")
    return moves[0]


# ── Endpoints ───────────────────────────────────────────────────────

@router.get("/dispatch/moves")
def list_moves(from_date: Optional[str] = None, to_date: Optional[str] = None,
               driver_id: Optional[str] = None, status: Optional[str] = None,
               user: dict = Depends(require_dispatch_read)):
    where, params = "", []
    if from_date:
        where += " AND m.move_date >= %s"; params.append(from_date)
    else:
        # Unfinished work never ages out. A pre-pull dated three weeks ago that nobody
        # started is precisely what dispatch needs to see; only finished or abandoned
        # moves fall out of the default window.
        where += (" AND (m.move_date >= current_date - 7"
                  "      OR m.status IN ('assigned', 'in_progress'))")
    if to_date:
        where += " AND m.move_date <= %s"; params.append(to_date)
    if driver_id:
        where += " AND m.driver_id = %s"; params.append(driver_id)
    if status:
        where += " AND m.status = %s"; params.append(status)
    conn = get_db()
    try:
        moves = fetch_moves(conn.cursor(), user["tenant_id"], where, tuple(params))
    finally:
        conn.close()
    # Same enrichment the driver app gets, so the board and the phone agree.
    from dispatch_api.container_info import attach_container_info, enrich_stops
    attach_container_info(moves)
    enrich_stops(moves)
    return {"moves": moves}


@router.get("/dispatch/moves/{move_id}")
def get_move(move_id: str, user: dict = Depends(require_dispatch_read)):
    conn = get_db()
    try:
        move = _get_move(conn.cursor(), user["tenant_id"], move_id)
    finally:
        conn.close()
    return {"move": move}


@router.post("/dispatch/moves")
def create_move(data: MoveCreate, user: dict = Depends(require_dispatch_write)):
    if data.move_type not in MOVE_TYPES:
        raise HTTPException(status_code=422, detail=f"Invalid move_type '{data.move_type}'")
    _validate_stops(data.stops)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM drivers WHERE id = %s AND tenant_id = %s AND is_active",
                    (data.driver_id, user["tenant_id"]))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Driver not found")
        cur.execute(
            """
            INSERT INTO moves (tenant_id, driver_id, move_date, move_type, container_number,
                               chassis_number, reference, customer_name, notes, sort_order, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (user["tenant_id"], data.driver_id, data.move_date, data.move_type,
             data.container_number, data.chassis_number, data.reference,
             data.customer_name, data.notes, data.sort_order, user["sub"]),
        )
        move_id = str(cur.fetchone()[0])
        _insert_stops(cur, user["tenant_id"], move_id, data.stops)
        audit(conn, user["tenant_id"], user["sub"], "create_move", "moves", move_id)
        conn.commit()
        move = _get_move(cur, user["tenant_id"], move_id)
    finally:
        conn.close()
    return {"move": move}


@router.put("/dispatch/moves/{move_id}")
def update_move(move_id: str, data: MoveUpdate, user: dict = Depends(require_dispatch_write)):
    if data.move_type is not None and data.move_type not in MOVE_TYPES:
        raise HTTPException(status_code=422, detail=f"Invalid move_type '{data.move_type}'")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT status FROM moves WHERE id = %s AND tenant_id = %s",
                    (move_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Move not found")
        if data.stops is not None and row[0] != "assigned":
            raise HTTPException(status_code=409,
                                detail="Stops can only be replaced while the move is still 'assigned'")
        if data.driver_id is not None:
            cur.execute("SELECT 1 FROM drivers WHERE id = %s AND tenant_id = %s AND is_active",
                        (data.driver_id, user["tenant_id"]))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Driver not found")
        fields, params = [], []
        for col in ("driver_id", "move_date", "move_type", "container_number",
                    "chassis_number", "reference", "customer_name", "notes", "sort_order"):
            val = getattr(data, col)
            if val is not None:
                fields.append(f"{col} = %s"); params.append(val)
        if fields:
            params.append(move_id)
            cur.execute(f"UPDATE moves SET {', '.join(fields)} WHERE id = %s", tuple(params))
        if data.stops is not None:
            _validate_stops(data.stops)
            cur.execute("DELETE FROM move_stops WHERE move_id = %s", (move_id,))
            _insert_stops(cur, user["tenant_id"], move_id, data.stops)
        audit(conn, user["tenant_id"], user["sub"], "update_move", "moves", move_id)
        conn.commit()
        move = _get_move(cur, user["tenant_id"], move_id)
    finally:
        conn.close()
    return {"move": move}


@router.post("/dispatch/moves/{move_id}/cancel")
def cancel_move(move_id: str, user: dict = Depends(require_dispatch_write)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE moves SET status = 'canceled' WHERE id = %s AND tenant_id = %s RETURNING id",
                    (move_id, user["tenant_id"]))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Move not found")
        audit(conn, user["tenant_id"], user["sub"], "cancel_move", "moves", move_id)
        conn.commit()
    finally:
        conn.close()
    return {"id": move_id, "status": "canceled"}


@router.delete("/dispatch/moves/{move_id}")
def delete_move(move_id: str, user: dict = Depends(require_dispatch_delete)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT status FROM moves WHERE id = %s AND tenant_id = %s",
                    (move_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Move not found")
        if row[0] != "assigned":
            raise HTTPException(status_code=409,
                                detail="Only moves still in 'assigned' can be deleted; cancel instead")
        cur.execute("DELETE FROM moves WHERE id = %s", (move_id,))
        audit(conn, user["tenant_id"], user["sub"], "delete_move", "moves", move_id)
        conn.commit()
    finally:
        conn.close()
    return {"deleted": True, "id": move_id}


class StopPatch(BaseModel):
    instructions: Optional[str] = None
    address: Optional[str] = None


@router.patch("/dispatch/stops/{stop_id}")
def patch_stop(stop_id: str, data: StopPatch, user: dict = Depends(require_dispatch_write)):
    """Edit one stop's note or address, whatever state the move is in.

    Deliberately separate from PUT /dispatch/moves, which replaces the whole stop list
    and only while the move is still 'assigned'. A gate code is most needed once the
    driver is already rolling, so this has to work then.
    """
    fields, params = [], []
    if data.instructions is not None:
        fields.append("instructions = %s")
        params.append(data.instructions.strip() or None)
    if data.address is not None:
        fields.append("address = %s")
        params.append(data.address.strip() or None)
    if not fields:
        raise HTTPException(status_code=422, detail="Nothing to update")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT move_id FROM move_stops WHERE id = %s AND tenant_id = %s",
                    (stop_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Stop not found")
        params.append(stop_id)
        cur.execute(f"UPDATE move_stops SET {', '.join(fields)}, updated_at = now() "
                    f"WHERE id = %s", tuple(params))
        audit(conn, user["tenant_id"], user["sub"], "update_stop", "move_stops", stop_id,
              {k: v for k, v in data.model_dump().items() if v is not None})
        conn.commit()
    finally:
        conn.close()
    return {"updated": True, "id": stop_id}


@router.get("/dispatch/documents/{doc_id}/file")
def get_document_file(doc_id: str, user: dict = Depends(require_dispatch_read)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT file_path, content_type FROM move_documents WHERE id = %s AND tenant_id = %s",
                    (doc_id, user["tenant_id"]))
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    return FileResponse(row[0], media_type=row[1])


@router.get("/dispatch/locations")
def list_driver_locations(user: dict = Depends(require_dispatch_read)):
    """Latest known position per driver in the caller's tenant (last 24h)."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT ON (dl.driver_id)
                   dl.driver_id, d.name, dl.lat, dl.lng, dl.accuracy,
                   dl.speed, dl.heading, dl.recorded_at,
                   d.driver_code, d.license_plate
            FROM driver_locations dl
            JOIN drivers d ON d.id = dl.driver_id
            WHERE dl.tenant_id = %s
              AND dl.recorded_at > now() - interval '24 hours'
            ORDER BY dl.driver_id, dl.recorded_at DESC
            """,
            (user["tenant_id"],),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    # driver_code/license_plate feed the map tag ("#1 · Talha Masood · 8ABC123").
    return {"locations": [
        {"driver_id": str(r[0]), "name": r[1], "lat": r[2], "lng": r[3],
         "accuracy": r[4], "speed": r[5], "heading": r[6],
         "recorded_at": r[7].isoformat(),
         "driver_code": r[8], "license_plate": r[9]}
        for r in rows
    ]}
