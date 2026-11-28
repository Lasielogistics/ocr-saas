"""Dispatcher-facing help requests raised by drivers from the app.

A driver hits Help on a move, types a short message, and the app posts it with their
position. dispatch.html polls the open list and pops it on screen.

The location stored on the request is a SNAPSHOT from when they asked — deliberately not
the driver's live position, which will have moved on by the time anyone looks.

Requires migration 006_pause_and_help.sql.

Deployed to /data/projects/tms/api/dispatch_api/help_requests.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from dispatch_api.dispatch import require_dispatch_read, require_dispatch_write
from dispatch_api.helpers import audit
from shared.auth import get_db

router = APIRouter(tags=["help-requests"])

ROW = """
    h.id, h.message, h.status, h.lat, h.lng, h.accuracy, h.created_at,
    h.acknowledged_at, h.resolved_at,
    d.id, d.name, d.driver_code, d.license_plate, d.phone,
    m.id, m.move_type, m.container_number, m.customer_name, m.move_date, m.status,
    u.full_name
"""


def _dict(r) -> dict:
    return {
        "id": str(r[0]),
        "message": r[1],
        "status": r[2],
        "lat": r[3], "lng": r[4], "accuracy": r[5],
        "created_at": r[6].isoformat() if r[6] else None,
        "acknowledged_at": r[7].isoformat() if r[7] else None,
        "resolved_at": r[8].isoformat() if r[8] else None,
        "driver": {
            "id": str(r[9]) if r[9] else None, "name": r[10],
            "driver_code": r[11], "license_plate": r[12], "phone": r[13],
        },
        # None when the driver asked for help outside any particular move.
        "move": ({
            "id": str(r[14]), "move_type": r[15], "container_number": r[16],
            "customer_name": r[17], "move_date": str(r[18]), "status": r[19],
        } if r[14] else None),
        "acknowledged_by": r[20],
    }


@router.get("/dispatch/help-requests")
def list_help_requests(status: Optional[str] = None, include_resolved: bool = False,
                       limit: int = 50, user: dict = Depends(require_dispatch_read)):
    """Newest first. Defaults to everything not yet resolved — what the popup watches."""
    where, params = ["h.tenant_id = %s"], [user["tenant_id"]]
    if status:
        where.append("h.status = %s"); params.append(status)
    elif not include_resolved:
        where.append("h.status <> 'resolved'")
    params.append(max(1, min(limit, 200)))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT {ROW}
              FROM help_requests h
              JOIN drivers d ON d.id = h.driver_id
              LEFT JOIN moves m ON m.id = h.move_id
              LEFT JOIN users u ON u.id = h.acknowledged_by
             WHERE {' AND '.join(where)}
             ORDER BY h.created_at DESC
             LIMIT %s
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"help_requests": [_dict(r) for r in rows]}


def _transition(request_id: str, user: dict, to: str) -> dict:
    stamp = "acknowledged" if to == "acknowledged" else "resolved"
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT status FROM help_requests WHERE id = %s AND tenant_id = %s",
                    (request_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Help request not found")
        cur.execute(
            f"UPDATE help_requests SET status = %s, {stamp}_at = now(), {stamp}_by = %s "
            f"WHERE id = %s",
            (to, user["sub"], request_id),
        )
        audit(conn, user["tenant_id"], user["sub"], f"help_request_{to}",
              "help_requests", request_id)
        conn.commit()
    finally:
        conn.close()
    return {"id": request_id, "status": to}


@router.post("/dispatch/help-requests/{request_id}/acknowledge")
def acknowledge(request_id: str, user: dict = Depends(require_dispatch_write)):
    """Seen — stops the popup reappearing while someone deals with it."""
    return _transition(request_id, user, "acknowledged")


@router.post("/dispatch/help-requests/{request_id}/resolve")
def resolve(request_id: str, user: dict = Depends(require_dispatch_write)):
    """Dealt with — drops off the live list entirely."""
    return _transition(request_id, user, "resolved")
