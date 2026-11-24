"""Suggestions / feature requests raised from the TMS.

Deletes are soft. The page's delete button hides a row; the record keeps living in
`suggestions` with deleted_at/deleted_by set, and can be restored. Nothing anyone bothered
to write down is ever actually destroyed.

Auth is "any signed-in TMS user" rather than a permission check, deliberately: no role in
role_permissions has rows for a `suggestions` resource, and require_permission only
short-circuits for role == 'admin', so a permission gate here would 403 every non-admin
forever. Everything is audited with the author's user id regardless.

Requires migration 005_suggestions.sql.

Deployed to /data/projects/tms/api/suggestions_api/suggestions.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from dispatch_api.helpers import audit
from shared.auth import decode_token, get_db

router = APIRouter(tags=["suggestions"])

STATUSES = ("requested", "need_info", "planned", "in_progress", "implemented", "declined")
AREAS = ("app", "website", "both", "other")
PRIORITIES = ("low", "normal", "high")

COLS = ("s.id, s.title, s.details, s.area, s.status, s.priority, "
        "s.created_at, s.updated_at, s.deleted_at, u.full_name, du.full_name")


def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


class SuggestionCreate(BaseModel):
    title: str
    details: Optional[str] = None
    area: str = "app"
    status: str = "requested"
    priority: str = "normal"


class SuggestionUpdate(BaseModel):
    title: Optional[str] = None
    details: Optional[str] = None
    area: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None


def _row(r) -> dict:
    return {
        "id": str(r[0]), "title": r[1], "details": r[2], "area": r[3],
        "status": r[4], "priority": r[5],
        "created_at": r[6].isoformat() if r[6] else None,
        "updated_at": r[7].isoformat() if r[7] else None,
        "deleted_at": r[8].isoformat() if r[8] else None,
        "created_by": r[9] or "—",
        "deleted_by": r[10],
    }


def _validate(area: Optional[str], status: Optional[str], priority: Optional[str]) -> None:
    if area is not None and area not in AREAS:
        raise HTTPException(status_code=422, detail=f"area must be one of {AREAS}")
    if status is not None and status not in STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {STATUSES}")
    if priority is not None and priority not in PRIORITIES:
        raise HTTPException(status_code=422, detail=f"priority must be one of {PRIORITIES}")


@router.get("/suggestions")
def list_suggestions(include_deleted: bool = False, status: Optional[str] = None,
                     area: Optional[str] = None, user: dict = Depends(get_user)):
    """Live suggestions newest first; pass include_deleted=true to see removed ones too."""
    where, params = ["s.tenant_id = %s"], [user["tenant_id"]]
    if not include_deleted:
        where.append("s.deleted_at IS NULL")
    if status:
        where.append("s.status = %s"); params.append(status)
    if area:
        where.append("s.area = %s"); params.append(area)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT {COLS}
              FROM suggestions s
              LEFT JOIN users u  ON u.id  = s.created_by
              LEFT JOIN users du ON du.id = s.deleted_by
             WHERE {' AND '.join(where)}
             ORDER BY s.created_at DESC
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"suggestions": [_row(r) for r in rows]}


@router.post("/suggestions")
def create_suggestion(data: SuggestionCreate, user: dict = Depends(get_user)):
    title = (data.title or "").strip()
    if not title:
        raise HTTPException(status_code=422, detail="Title is required")
    _validate(data.area, data.status, data.priority)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO suggestions (tenant_id, title, details, area, status, priority, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
            (user["tenant_id"], title, data.details, data.area, data.status,
             data.priority, user["sub"]),
        )
        new_id = str(cur.fetchone()[0])
        audit(conn, user["tenant_id"], user["sub"], "create_suggestion",
              "suggestions", new_id, {"title": title, "area": data.area})
        conn.commit()
        cur.execute(
            f"""SELECT {COLS} FROM suggestions s
                LEFT JOIN users u ON u.id = s.created_by
                LEFT JOIN users du ON du.id = s.deleted_by
                WHERE s.id = %s""",
            (new_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    return _row(row)


@router.patch("/suggestions/{suggestion_id}")
def update_suggestion(suggestion_id: str, data: SuggestionUpdate,
                      user: dict = Depends(get_user)):
    """Inline edits from the page. Only the fields sent are touched."""
    _validate(data.area, data.status, data.priority)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM suggestions WHERE id = %s AND tenant_id = %s",
                    (suggestion_id, user["tenant_id"]))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Suggestion not found")

        fields, params, changed = [], [], {}
        for col in ("title", "details", "area", "status", "priority"):
            val = getattr(data, col)
            if val is None:
                continue
            if col == "title" and not str(val).strip():
                raise HTTPException(status_code=422, detail="Title cannot be empty")
            fields.append(f"{col} = %s"); params.append(val); changed[col] = val
        if fields:
            params.append(suggestion_id)
            cur.execute(f"UPDATE suggestions SET {', '.join(fields)} WHERE id = %s", tuple(params))
            audit(conn, user["tenant_id"], user["sub"], "update_suggestion",
                  "suggestions", suggestion_id, changed)
            conn.commit()

        cur.execute(
            f"""SELECT {COLS} FROM suggestions s
                LEFT JOIN users u ON u.id = s.created_by
                LEFT JOIN users du ON du.id = s.deleted_by
                WHERE s.id = %s""",
            (suggestion_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    return _row(row)


@router.delete("/suggestions/{suggestion_id}")
def remove_suggestion(suggestion_id: str, user: dict = Depends(get_user)):
    """Soft delete — hides it from the page, keeps the record."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT deleted_at FROM suggestions WHERE id = %s AND tenant_id = %s",
                    (suggestion_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Suggestion not found")
        if row[0] is not None:
            return {"removed": True, "already_removed": True, "id": suggestion_id}
        cur.execute(
            "UPDATE suggestions SET deleted_at = now(), deleted_by = %s WHERE id = %s",
            (user["sub"], suggestion_id),
        )
        audit(conn, user["tenant_id"], user["sub"], "remove_suggestion",
              "suggestions", suggestion_id)
        conn.commit()
    finally:
        conn.close()
    return {"removed": True, "already_removed": False, "id": suggestion_id}


@router.post("/suggestions/{suggestion_id}/restore")
def restore_suggestion(suggestion_id: str, user: dict = Depends(get_user)):
    """Undo a soft delete — possible precisely because the row was never destroyed."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM suggestions WHERE id = %s AND tenant_id = %s",
                    (suggestion_id, user["tenant_id"]))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Suggestion not found")
        cur.execute(
            "UPDATE suggestions SET deleted_at = NULL, deleted_by = NULL WHERE id = %s",
            (suggestion_id,),
        )
        audit(conn, user["tenant_id"], user["sub"], "restore_suggestion",
              "suggestions", suggestion_id)
        conn.commit()
    finally:
        conn.close()
    return {"restored": True, "id": suggestion_id}
