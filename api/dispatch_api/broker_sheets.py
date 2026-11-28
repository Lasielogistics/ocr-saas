"""Read-only endpoints exposing the mirrored broker Google Sheet.

Reads the separate `broker_sheets` database (populated by /data/projects/broker-sync/sync.py),
not `tms_main`. Deployed to /data/projects/tms/api/dispatch_api/broker_sheets.py and registered
in api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import os

import psycopg2
from fastapi import APIRouter, Depends, HTTPException

from dispatch_api.dispatch import require_dispatch_read, require_dispatch_write
from shared.auth import DATABASE_URL

router = APIRouter(tags=["broker-sheets"])

# Same Postgres server/creds as tms_main, different database.
BROKER_DATABASE_URL = os.getenv(
    "BROKER_DATABASE_URL",
    DATABASE_URL.rsplit("/", 1)[0] + "/broker_sheets",
)


def _mirror_conn():
    return psycopg2.connect(BROKER_DATABASE_URL)


@router.get("/dispatch/broker-sheets")
def list_tabs(user: dict = Depends(require_dispatch_read)):
    """All mirrored tabs with their headers + last sync status."""
    conn = _mirror_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT gid, title, sheet_index, headers, row_count,
                   last_success, last_error, last_attempt
            FROM sheet_tabs
            ORDER BY sheet_index, gid
            """
        )
        rows = cur.fetchall()
        req = _latest_request(cur)
    finally:
        conn.close()
    return {"sync_request": req, "tabs": [
        {
            "gid": r[0], "title": r[1], "sheet_index": r[2],
            "headers": r[3], "row_count": r[4],
            "last_success": r[5].isoformat() if r[5] else None,
            "last_error": r[6],
            "last_attempt": r[7].isoformat() if r[7] else None,
        }
        for r in rows
    ]}


def _latest_request(cur):
    """Most recent 'Sync now' request (table sync_requests, see broker-sync/schema.sql)."""
    cur.execute("""SELECT id, requested_at, requested_by, started_at, done_at, ok, message
                     FROM sync_requests ORDER BY id DESC LIMIT 1""")
    r = cur.fetchone()
    if not r:
        return None
    iso = lambda v: v.isoformat() if v else None
    return {"id": r[0], "requested_at": iso(r[1]), "requested_by": r[2], "started_at": iso(r[3]),
            "done_at": iso(r[4]), "ok": r[5], "message": r[6]}


@router.post("/dispatch/broker-sheets/sync")
def request_sync(user: dict = Depends(require_dispatch_write)):
    """Ask for a sync now. Postgres NOTIFY wakes the broker-sync service (broker-sync/
    daemon.py, LISTEN broker_sync) at once; a request already waiting is reused."""
    conn = _mirror_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM sync_requests WHERE done_at IS NULL ORDER BY id DESC LIMIT 1")
        if not cur.fetchone():
            cur.execute("INSERT INTO sync_requests (requested_by) VALUES (%s)",
                        (user.get("full_name") or user.get("email") or user.get("sub"),))
        cur.execute("SELECT pg_notify('broker_sync', '')")   # delivered on commit
        conn.commit()
        req = _latest_request(cur)
    finally:
        conn.close()
    return {"sync_request": req}


@router.get("/dispatch/broker-sheets/{gid}/rows")
def tab_rows(gid: int, user: dict = Depends(require_dispatch_read)):
    """Rows for one tab, in sheet order, plus that tab's headers."""
    conn = _mirror_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT headers FROM sheet_tabs WHERE gid = %s", (gid,))
        trow = cur.fetchone()
        if not trow:
            raise HTTPException(status_code=404, detail="Tab not found")
        headers = trow[0]
        cur.execute(
            "SELECT row_index, data FROM sheet_rows WHERE gid = %s ORDER BY row_index",
            (gid,),
        )
        data_rows = cur.fetchall()
    finally:
        conn.close()
    return {
        "headers": headers,
        "rows": [{"row_index": r[0], "data": r[1]} for r in data_rows],
    }
