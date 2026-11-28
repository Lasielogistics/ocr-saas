"""Terminal watchlist events from every terminal, as one feed for site-wide notifications.

Suggestion c60e9236: "we should get notification when container available". The terminal
watchlists already turn each change in what a terminal says about a container into an
event row -- APM TERMPoint (termpoint_watch_events, written by api/apm/watchlist.py) and
ITS (its_watch_events, api/its/watchlist.py). This endpoint reads both so ui/notify.js,
loaded on every page via sidebar.js, can alert on them with one poll.

Each event carries a `category` the browser filters on: 'available' (container is ready /
available for pickup) is what c60e9236 asks for; the rest are passed through so other
alerts can be switched on without another endpoint.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from dispatch_api.dispatch import require_dispatch_read
from shared.auth import get_db

router = APIRouter(tags=["terminal-alerts"])

# (terminal kind) -> category. Anything unlisted is category 'other'.
CATEGORY = {
    ("apm", "ready"): "available",
    ("its", "available"): "available",
    ("apm", "not_ready"): "unavailable",
    ("its", "unavailable"): "unavailable",
    ("apm", "appt_new"): "appointment",
    ("apm", "appt_moved"): "appointment",
    ("apm", "appt_status"): "appointment",
    ("apm", "appt_gone"): "appointment",
    ("apm", "warning_new"): "warning",
    ("apm", "lfd_soon"): "lfd",
    ("its", "hold_added"): "hold",
    ("its", "hold_released"): "hold",
}
TERMINAL_LABEL = {"apm": "APM Terminals", "its": "ITS"}


@router.get("/dispatch/terminal-alerts")
def terminal_alerts(since: Optional[str] = None, limit: int = 50,
                    user: dict = Depends(require_dispatch_read)):
    """Newest first. `since` (ISO) returns only events strictly after it; without it,
    the last 24 hours. `server_time` lets the client seed its cursor without trusting
    the browser clock."""
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="since must be an ISO timestamp")
    else:
        since_dt = datetime.now(timezone.utc) - timedelta(hours=24)
    limit = max(1, min(limit, 200))

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM (
              SELECT 'apm' AS terminal, id, container_num, kind, level, message, created_at
                FROM termpoint_watch_events
               WHERE tenant_id = %(t)s AND created_at > %(s)s
              UNION ALL
              SELECT 'its', id, container_num, kind, level, message, created_at
                FROM its_watch_events
               WHERE tenant_id = %(t)s AND created_at > %(s)s AND NOT mock
            ) e
            ORDER BY created_at DESC
            LIMIT %(n)s
            """,
            {"t": user["tenant_id"], "s": since_dt, "n": limit},
        )
        rows = cur.fetchall()
        cur.execute("SELECT now()")
        server_time = cur.fetchone()[0]
    finally:
        conn.close()

    return {
        "server_time": server_time.isoformat(),
        "events": [{
            "id": f"{r[0]}:{r[1]}",
            "terminal": r[0],
            "terminal_label": TERMINAL_LABEL[r[0]],
            "container": r[2],
            "kind": r[3],
            "category": CATEGORY.get((r[0], r[3]), "other"),
            "level": r[4],
            "message": r[5],
            "at": r[6].isoformat(),
        } for r in rows],
    }
