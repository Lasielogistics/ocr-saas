"""Suggestions / feature requests raised from the TMS.

Deletes are soft. The page's delete button hides a row; the record keeps living in
`suggestions` with deleted_at/deleted_by set, and can be restored. Nothing anyone bothered
to write down is ever actually destroyed.

Auth is "any signed-in TMS user" rather than a permission check, deliberately: no role in
role_permissions has rows for a `suggestions` resource, and require_permission only
short-circuits for role == 'admin', so a permission gate here would 403 every non-admin
forever. Everything is audited with the author's user id regardless.

Requires migrations 005_suggestions.sql and 022_suggestion_attachments.sql.

Screenshots: images uploaded per suggestion, stored under
DISPATCH_DOCS_DIR/{tenant}/suggestions/{suggestion_id}/ and listed on each row as
`attachments`. Removing one is soft too.

Deployed to /data/projects/tms/api/suggestions_api/suggestions.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from dispatch_api.helpers import audit
from shared.auth import decode_token, get_db

router = APIRouter(tags=["suggestions"])

STATUSES = ("requested", "need_info", "planned", "in_progress", "implemented", "declined")
AREAS = ("app", "website", "both", "other")
PRIORITIES = ("low", "normal", "high")

DOCS_DIR = Path(os.getenv("DISPATCH_DOCS_DIR", "/data/dispatch-docs"))
# nginx caps /api/ request bodies at 1 MB, so the page shrinks big screenshots before
# sending; this limit is the backstop.
MAX_IMAGE = 10 * 1024 * 1024
IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
MAX_PER_SUGGESTION = 20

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
    out = [_row(r) for r in rows]
    if out:
        atts = _attachments(user["tenant_id"], [s["id"] for s in out])
        for s in out:
            s["attachments"] = atts.get(s["id"], [])
    return {"suggestions": out}


def _att_row(r) -> dict:
    return {"id": str(r[0]), "content_type": r[2], "file_size": r[3], "name": r[4],
            "created_at": r[5].isoformat() if r[5] else None, "uploaded_by": r[6] or "—"}


def _attachments(tenant_id: str, ids: list) -> dict:
    """Live screenshots for the given suggestions, oldest first, keyed by suggestion id."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT a.id, a.suggestion_id, a.content_type, a.file_size, a.original_name,
                   a.created_at, u.full_name
              FROM suggestion_attachments a
              LEFT JOIN users u ON u.id = a.uploaded_by
             WHERE a.tenant_id = %s AND a.suggestion_id = ANY(%s::uuid[]) AND a.deleted_at IS NULL
             ORDER BY a.created_at
            """,
            (tenant_id, ids),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    out: dict = {}
    for r in rows:
        out.setdefault(str(r[1]), []).append(_att_row(r))
    return out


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


# ── Screenshots ──────────────────────────────────────────────────────────────

def _live_suggestion(cur, suggestion_id: str, tenant_id: str) -> None:
    cur.execute("SELECT deleted_at FROM suggestions WHERE id = %s AND tenant_id = %s",
                (suggestion_id, tenant_id))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    if row[0] is not None:
        raise HTTPException(status_code=409, detail="Restore the suggestion before changing its screenshots")


@router.post("/suggestions/{suggestion_id}/attachments")
async def add_attachment(suggestion_id: str, file: UploadFile = File(...),
                         user: dict = Depends(get_user)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(content) > MAX_IMAGE:
        raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")
    ctype = (file.content_type or "").lower()
    if ctype not in IMAGE_TYPES:
        raise HTTPException(status_code=422, detail="Only PNG, JPEG, WebP or GIF images are accepted")

    conn = get_db()
    try:
        cur = conn.cursor()
        _live_suggestion(cur, suggestion_id, user["tenant_id"])
        cur.execute("SELECT count(*) FROM suggestion_attachments WHERE suggestion_id = %s AND deleted_at IS NULL",
                    (suggestion_id,))
        if cur.fetchone()[0] >= MAX_PER_SUGGESTION:
            raise HTTPException(status_code=422, detail=f"At most {MAX_PER_SUGGESTION} screenshots per suggestion")

        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        dest = DOCS_DIR / user["tenant_id"] / "suggestions" / suggestion_id / f"{ts}{IMAGE_TYPES[ctype]}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

        name = (file.filename or "")[:200] or None
        cur.execute(
            """
            INSERT INTO suggestion_attachments (tenant_id, suggestion_id, file_path, content_type,
                                                file_size, original_name, uploaded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
            (user["tenant_id"], suggestion_id, str(dest), ctype, len(content), name, user["sub"]),
        )
        att_id = str(cur.fetchone()[0])
        audit(conn, user["tenant_id"], user["sub"], "add_suggestion_screenshot",
              "suggestion_attachments", att_id,
              {"suggestion_id": suggestion_id, "content_type": ctype, "file_size": len(content), "name": name})
        conn.commit()
        cur.execute(
            """SELECT a.id, a.suggestion_id, a.content_type, a.file_size, a.original_name, a.created_at, u.full_name
                 FROM suggestion_attachments a LEFT JOIN users u ON u.id = a.uploaded_by WHERE a.id = %s""",
            (att_id,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    return _att_row(row)


@router.get("/suggestions/{suggestion_id}/attachments/{attachment_id}")
def get_attachment(suggestion_id: str, attachment_id: str, user: dict = Depends(get_user)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT file_path, content_type FROM suggestion_attachments
                WHERE id = %s AND suggestion_id = %s AND tenant_id = %s""",
            (attachment_id, suggestion_id, user["tenant_id"]),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if not row or not Path(row[0]).is_file():
        raise HTTPException(status_code=404, detail="Screenshot not found")
    return FileResponse(row[0], media_type=row[1], headers={"Cache-Control": "private, max-age=86400"})


@router.delete("/suggestions/{suggestion_id}/attachments/{attachment_id}")
def remove_attachment(suggestion_id: str, attachment_id: str, user: dict = Depends(get_user)):
    """Soft delete: hidden from the page, file and row kept."""
    conn = get_db()
    try:
        cur = conn.cursor()
        _live_suggestion(cur, suggestion_id, user["tenant_id"])
        cur.execute(
            """UPDATE suggestion_attachments SET deleted_at = now(), deleted_by = %s
                WHERE id = %s AND suggestion_id = %s AND tenant_id = %s AND deleted_at IS NULL""",
            (user["sub"], attachment_id, suggestion_id, user["tenant_id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Screenshot not found")
        audit(conn, user["tenant_id"], user["sub"], "remove_suggestion_screenshot",
              "suggestion_attachments", attachment_id, {"suggestion_id": suggestion_id})
        conn.commit()
    finally:
        conn.close()
    return {"removed": True, "id": attachment_id}
