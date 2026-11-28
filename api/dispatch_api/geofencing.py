"""Geofence evaluation, plus the dispatcher's fence editor and event feed.

Detection runs server-side against the fixes /driver/location already receives (roughly
every 45s, or every 25m of movement). That is deliberate: the phone would otherwise need
GeofencingClient, re-registration on every move change, and ACCESS_BACKGROUND_LOCATION,
whereas the server already has the whole stream. It also means arrival and departure work
against whatever APK the driver is carrying.

The cost of that choice is honest to state: location is only reported while the driver has
active work (LocationController.isActive), so a fence crossing off-shift is invisible. That
is the window that matters for detention anyway.

Requires migration 008_geofences.sql.

Deployed to /data/projects/tms/api/dispatch_api/geofencing.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import math
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from dispatch_api.helpers import audit
from shared.auth import get_db, require_permission
from dispatch_api.dispatch import get_user, require_dispatch_read, require_dispatch_write

router = APIRouter(tags=["geofencing"])

# A fix worse than this is not evidence of anything -- a 500m-accurate point "inside" a
# 600m fence tells you nothing. Skip rather than manufacture an arrival.
MAX_USABLE_ACCURACY_M = 200.0

# Leave at 1.25x the radius rather than exactly the radius, so a driver parked on the
# boundary does not generate a stream of alternating enter/exit rows.
EXIT_HYSTERESIS = 1.25

EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _words(s: Optional[str]) -> set[str]:
    return set(re.split(r"[^A-Za-z0-9]+", (s or "").upper())) - {""}


def _live_stop_for(cur, tenant_id: str, driver_id: str, fence: dict) -> tuple:
    """Best guess at which stop the driver is at: an unfinished stop, on a live move of
    theirs, whose type matches the fence and whose location names the fence.

    Returns (move_id, stop_id), either of which may be None. A wrong link is worse than
    no link -- detention gets argued over -- so this only matches on the fence's own
    aliases rather than taking the nearest stop.
    """
    cur.execute(
        """
        SELECT s.id, s.move_id, s.location_name, s.address
          FROM move_stops s
          JOIN moves m ON m.id = s.move_id
         WHERE m.tenant_id = %s AND m.driver_id = %s
           AND m.status IN ('assigned', 'in_progress')
           AND s.status <> 'done' AND s.status <> 'skipped'
           AND s.stop_type = %s
         ORDER BY s.seq
        """,
        (tenant_id, driver_id, fence["kind"] if fence["kind"] in ("port", "yard", "customer") else "other"),
    )
    candidates = cur.fetchall()
    if not candidates:
        return None, None
    wanted = {fence["name"].upper()} | {a.upper() for a in (fence["aliases"] or [])}
    for stop_id, move_id, location_name, address in candidates:
        if wanted & (_words(location_name) | _words(address)):
            return str(move_id), str(stop_id)
    # A yard has exactly one plausible meaning, so fall back to the first unfinished one.
    if fence["kind"] == "yard":
        return str(candidates[0][1]), str(candidates[0][0])
    return None, None


def evaluate_position(conn, tenant_id: str, driver_id: str, lat: float, lng: float,
                      accuracy: Optional[float]) -> list[dict]:
    """Compare a fix against every live fence and record any crossing.

    Called from POST /driver/location. Never raises into the caller: a geofencing problem
    must not cost us the location fix itself.
    """
    if accuracy is not None and accuracy > MAX_USABLE_ACCURACY_M:
        return []
    cur = conn.cursor()
    cur.execute(
        """
        SELECT g.id, g.name, g.kind, g.lat, g.lng, g.radius_m, g.aliases,
               (SELECT e.event FROM geofence_events e
                 WHERE e.geofence_id = g.id AND e.driver_id = %s
                 ORDER BY e.occurred_at DESC LIMIT 1)
          FROM geofences g
         WHERE g.tenant_id = %s AND g.is_active AND g.verified
        """,
        (driver_id, tenant_id),
    )
    fired = []
    for gid, name, kind, glat, glng, radius, aliases, last_event in cur.fetchall():
        distance = haversine_m(lat, lng, float(glat), float(glng))
        was_inside = last_event == "enter"
        if not was_inside and distance <= radius:
            event = "enter"
        elif was_inside and distance > radius * EXIT_HYSTERESIS:
            event = "exit"
        else:
            continue
        fence = {"name": name, "kind": kind, "aliases": aliases}
        move_id, stop_id = _live_stop_for(cur, tenant_id, driver_id, fence)
        cur.execute(
            """
            INSERT INTO geofence_events (tenant_id, geofence_id, driver_id, move_id,
                                         stop_id, event, lat, lng, accuracy)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, occurred_at
            """,
            (tenant_id, str(gid), driver_id, move_id, stop_id, event, lat, lng, accuracy),
        )
        eid, occurred = cur.fetchone()
        fired.append({"id": str(eid), "geofence": name, "kind": kind, "event": event,
                      "move_id": move_id, "stop_id": stop_id,
                      "occurred_at": occurred.isoformat(), "distance_m": round(distance)})
    if fired:
        conn.commit()
    return fired


# ── Dispatcher API ───────────────────────────────────────────────────

class GeofenceUpdate(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    radius_m: Optional[int] = None
    name: Optional[str] = None
    kind: Optional[str] = None
    aliases: Optional[list[str]] = None
    verified: Optional[bool] = None
    is_active: Optional[bool] = None


def _fence_row(r) -> dict:
    return {"id": str(r[0]), "name": r[1], "kind": r[2], "lat": float(r[3]),
            "lng": float(r[4]), "radius_m": r[5], "aliases": r[6],
            "verified": r[7], "is_active": r[8]}


FENCE_COLS = "g.id, g.name, g.kind, g.lat, g.lng, g.radius_m, g.aliases, g.verified, g.is_active"


@router.get("/dispatch/geofences")
def list_geofences(user: dict = Depends(require_dispatch_read)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT {FENCE_COLS} FROM geofences g WHERE g.tenant_id = %s "
                    f"ORDER BY g.kind, g.name", (user["tenant_id"],))
        fences = [_fence_row(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return {"geofences": fences,
            "unverified": sum(1 for f in fences if not f["verified"])}


@router.patch("/dispatch/geofences/{fence_id}")
def update_geofence(fence_id: str, data: GeofenceUpdate,
                    user: dict = Depends(require_dispatch_write)):
    """Move a pin, resize it, or confirm it. Placing a fence marks it verified, which is
    what takes it live -- an unverified fence records nothing."""
    if data.kind is not None and data.kind not in ("port", "yard", "customer", "other"):
        raise HTTPException(status_code=422, detail="kind must be port, yard, customer or other")
    if data.radius_m is not None and not (50 <= data.radius_m <= 5000):
        raise HTTPException(status_code=422, detail="radius_m must be between 50 and 5000")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM geofences WHERE id = %s AND tenant_id = %s",
                    (fence_id, user["tenant_id"]))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Geofence not found")
        fields, params, changed = [], [], {}
        for col in ("lat", "lng", "radius_m", "name", "kind", "aliases", "verified", "is_active"):
            val = getattr(data, col)
            if val is None:
                continue
            fields.append(f"{col} = %s"); params.append(val); changed[col] = val
        if fields:
            fields.append("updated_at = now()")
            params.append(fence_id)
            cur.execute(f"UPDATE geofences SET {', '.join(fields)} WHERE id = %s", tuple(params))
            audit(conn, user["tenant_id"], user["sub"], "update_geofence",
                  "geofences", fence_id, changed)
            conn.commit()
        cur.execute(f"SELECT {FENCE_COLS} FROM geofences g WHERE g.id = %s", (fence_id,))
        row = cur.fetchone()
    finally:
        conn.close()
    return _fence_row(row)


@router.get("/dispatch/geofence-events")
def list_events(limit: int = 100, driver_id: Optional[str] = None,
                move_id: Optional[str] = None, user: dict = Depends(require_dispatch_read)):
    """Recent crossings, newest first — what the board shows as 'arrived at APM 14:02'."""
    limit = max(1, min(limit, 500))
    where, params = ["e.tenant_id = %s"], [user["tenant_id"]]
    if driver_id:
        where.append("e.driver_id = %s"); params.append(driver_id)
    if move_id:
        where.append("e.move_id = %s"); params.append(move_id)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT e.id, g.name, g.kind, e.event, e.occurred_at, e.move_id, e.stop_id,
                   d.name, e.driver_id
              FROM geofence_events e
              JOIN geofences g ON g.id = e.geofence_id
              LEFT JOIN drivers d ON d.id = e.driver_id
             WHERE {' AND '.join(where)}
             ORDER BY e.occurred_at DESC LIMIT {limit}
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"events": [{
        "id": str(r[0]), "geofence": r[1], "kind": r[2], "event": r[3],
        "occurred_at": r[4].isoformat(), "move_id": str(r[5]) if r[5] else None,
        "stop_id": str(r[6]) if r[6] else None, "driver_name": r[7],
        "driver_id": str(r[8]),
    } for r in rows]}


@router.get("/dispatch/dwell")
def dwell(move_id: Optional[str] = None, driver_id: Optional[str] = None,
          limit: int = 100, user: dict = Depends(require_dispatch_read)):
    """Time on the ground per fence visit — the number detention is argued over.

    Pairs each enter with the next exit for the same driver and fence. A visit still open
    reports minutes_so_far with no exit, because a driver sitting at a terminal right now
    is exactly the one worth looking at.
    """
    limit = max(1, min(limit, 500))
    where, params = ["e.tenant_id = %s"], [user["tenant_id"]]
    if move_id:
        where.append("e.move_id = %s"); params.append(move_id)
    if driver_id:
        where.append("e.driver_id = %s"); params.append(driver_id)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            WITH paired AS (
                SELECT e.id, e.driver_id, e.geofence_id, e.move_id, e.stop_id,
                       e.occurred_at AS entered,
                       LEAD(e.occurred_at) OVER w AS next_at,
                       LEAD(e.event)       OVER w AS next_event,
                       e.event
                  FROM geofence_events e
                 WHERE {' AND '.join(where)}
                WINDOW w AS (PARTITION BY e.driver_id, e.geofence_id ORDER BY e.occurred_at)
            )
            SELECT p.id, g.name, g.kind, d.name, p.move_id, p.stop_id, p.entered,
                   CASE WHEN p.next_event = 'exit' THEN p.next_at END AS left_at
              FROM paired p
              JOIN geofences g ON g.id = p.geofence_id
              LEFT JOIN drivers d ON d.id = p.driver_id
             WHERE p.event = 'enter'
             ORDER BY p.entered DESC LIMIT {limit}
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    out = []
    for r in rows:
        entered, left_at = r[6], r[7]
        minutes = round((left_at - entered).total_seconds() / 60) if left_at else None
        out.append({
            "id": str(r[0]), "geofence": r[1], "kind": r[2], "driver_name": r[3],
            "move_id": str(r[4]) if r[4] else None,
            "stop_id": str(r[5]) if r[5] else None,
            "entered_at": entered.isoformat(),
            "left_at": left_at.isoformat() if left_at else None,
            "minutes": minutes,
            "open": left_at is None,
        })
    return {"visits": out}
