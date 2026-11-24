"""What drivers are doing in the app, as one feed for the dispatch board.

Suggestion 9579bc78: "dispatcher should get notification of driver action". Nothing new
is recorded for this -- every driver action already writes an audit_log row (user_id NULL,
action driver_*), and geofence crossings have their own table. This endpoint just merges
the two, newest first, with enough context (driver, container, stop) to read at a glance.

dispatch.html polls it with ?since=<newest seen> and turns new rows into toasts and
desktop notifications.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from dispatch_api.dispatch import require_dispatch_read
from shared.auth import get_db

router = APIRouter(tags=["driver-activity"])

# Driver-initiated audit actions. driver_invite* look similar but are dispatcher actions.
DRIVER_ACTIONS = (
    "driver_stop_status", "driver_upload_document", "driver_pause_move",
    "driver_resume_move", "driver_request_help",
)

STOP_VERB = {"en_route": "is on the way to", "arrived": "arrived at", "done": "finished at",
             "skipped": "skipped"}
STOP_KIND = {"yard": "yard", "port": "terminal", "customer": "customer", "other": "stop"}


def _text(kind: str, d: dict) -> str:
    """One readable sentence, without the driver's name (the UI puts that first)."""
    if kind == "driver_stop_status":
        verb = STOP_VERB.get(d.get("status"), "updated")
        place = d.get("stop_name") or STOP_KIND.get(d.get("stop_type"), "a stop")
        return f"{verb} {place}"
    if kind == "driver_upload_document":
        doc = (d.get("doc_type") or "document").upper()
        return f"uploaded {doc}" + (f" ({d['stage']})" if d.get("stage") else "")
    if kind == "driver_pause_move":
        return "paused the load" + (f" -- {d['reason']}" if d.get("reason") else "")
    if kind == "driver_resume_move":
        return "resumed the load"
    if kind == "driver_request_help":
        return "asked for help" + (f": {d['message']}" if d.get("message") else "")
    if kind == "geofence_enter":
        return f"entered {d.get('geofence') or 'a fence'}"
    if kind == "geofence_exit":
        return f"left {d.get('geofence') or 'a fence'}"
    return kind


# Severity drives the UI: 'alert' always notifies, 'info' only shows in the feed + toast.
SEVERITY = {"driver_pause_move": "alert", "driver_request_help": "alert"}


@router.get("/dispatch/driver-activity")
def driver_activity(since: Optional[str] = None, limit: int = 40,
                    user: dict = Depends(require_dispatch_read)):
    """Newest first. `since` (ISO timestamp) returns only events strictly after it;
    without it, the last 24 hours."""
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="since must be an ISO timestamp")
    else:
        since_dt = datetime.now(timezone.utc) - timedelta(hours=24)
    limit = max(1, min(limit, 200))
    tenant = user["tenant_id"]

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT a.id, a.action, a.created_at, a.details,
                   d.id, d.name, d.driver_code,
                   m.id, m.move_type, m.container_number, m.customer_name,
                   s.stop_type, s.location_name,
                   h.message
              FROM audit_log a
              LEFT JOIN drivers d
                     ON d.id::text = a.details->>'driver_id' AND d.tenant_id = a.tenant_id
              LEFT JOIN move_stops s
                     ON a.resource = 'move_stops' AND s.id = a.resource_id
              LEFT JOIN move_documents md
                     ON a.resource = 'move_documents' AND md.id = a.resource_id
              LEFT JOIN help_requests h
                     ON a.resource = 'help_requests' AND h.id = a.resource_id
              LEFT JOIN moves m
                     ON m.id = COALESCE(s.move_id, md.move_id, h.move_id,
                                        CASE WHEN a.resource = 'moves' THEN a.resource_id END)
             WHERE a.tenant_id = %s AND a.user_id IS NULL
               AND a.action = ANY(%s) AND a.created_at > %s
             ORDER BY a.created_at DESC
             LIMIT %s
            """,
            (tenant, list(DRIVER_ACTIONS), since_dt, limit),
        )
        audit_rows = cur.fetchall()
        cur.execute(
            """
            SELECT e.id, 'geofence_' || e.event, e.occurred_at, g.name,
                   d.id, d.name, d.driver_code,
                   m.id, m.move_type, m.container_number, m.customer_name
              FROM geofence_events e
              JOIN geofences g ON g.id = e.geofence_id
              JOIN drivers d ON d.id = e.driver_id
              LEFT JOIN moves m ON m.id = e.move_id
             WHERE e.tenant_id = %s AND e.occurred_at > %s
             ORDER BY e.occurred_at DESC
             LIMIT %s
            """,
            (tenant, since_dt, limit),
        )
        fence_rows = cur.fetchall()
    finally:
        conn.close()

    events = []
    for r in audit_rows:
        details = dict(r[3] or {})
        details.update({"stop_type": r[11], "stop_name": r[12], "message": r[13]})
        events.append(_event(r[0], r[1], r[2], details, r[4:11]))
    for r in fence_rows:
        events.append(_event(r[0], r[1], r[2], {"geofence": r[3]}, r[4:11]))
    events.sort(key=lambda e: e["at"], reverse=True)
    return {"events": events[:limit]}


def _event(eid, kind, at, details, ctx) -> dict:
    driver_id, driver_name, driver_code, move_id, move_type, container, customer = ctx
    return {
        "id": str(eid),
        "kind": kind,
        "severity": SEVERITY.get(kind, "info"),
        "at": at.isoformat(),
        "text": _text(kind, details),
        "driver": {"id": str(driver_id) if driver_id else None,
                   "name": driver_name, "driver_code": driver_code},
        "move": ({"id": str(move_id), "move_type": move_type,
                  "container_number": container, "customer_name": customer}
                 if move_id else None),
    }
