"""Container-level dispatch documents (POD/EIR) for the dispatch board.

Driver uploads arrive through driver_portal.py anchored to a move stop. Dispatchers
need to file scans for containers that were never dispatched through the TMS, so these
endpoints anchor documents to the container number + lifecycle stage instead, letting
both copies sit side by side on the same stage (e.g. EIR_Driver and EIR_Talha_Masood).

Requires migration 003_container_documents.sql.

Deployed to /data/projects/tms/api/dispatch_api/container_docs.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from dispatch_api.dispatch import require_dispatch_read, require_dispatch_write
from dispatch_api.helpers import audit
from shared.auth import get_db

router = APIRouter(tags=["container-docs"])

DOCS_DIR = Path(os.getenv("DISPATCH_DOCS_DIR", "/data/dispatch-docs"))
MAX_UPLOAD = 15 * 1024 * 1024
DOC_TYPES = ("pod", "eir", "photo")
STAGES = ("outgate", "delivery", "ingate", "other")
# Scans come off a flatbed or a phone, so PDF has to be accepted alongside images.
CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "application/pdf": ".pdf",
}

CONTAINER_RE = re.compile(r"^[A-Za-z0-9-]{4,20}$")


def _norm(container_number: str) -> str:
    cn = (container_number or "").strip().upper()
    if not CONTAINER_RE.match(cn):
        raise HTTPException(status_code=422, detail="Invalid container number")
    return cn


def _label(doc_type: str, driver_name: str | None, user_name: str | None) -> str:
    """EIR_Driver for the driver's copy, EIR_Talha_Masood for a dispatcher's scan."""
    base = (doc_type or "doc").upper()
    if driver_name:
        return f"{base}_Driver"
    if user_name:
        return f"{base}_{user_name.strip().replace(' ', '_')}"
    return base


@router.get("/dispatch/containers/{container_number}/info")
def container_gate_info(container_number: str,
                        user: dict = Depends(require_dispatch_read)):
    """Gate detail for one container — same derivation the driver app sees.

    Exposed so dispatch.html doesn't reimplement the PIN rule in JavaScript and drift
    from the server.
    """
    from dispatch_api.container_info import fetch_container_info

    cn = _norm(container_number)
    return {"container_number": cn, "info": fetch_container_info([cn]).get(cn)}


@router.get("/dispatch/containers/{container_number}/documents")
def list_container_documents(container_number: str,
                             user: dict = Depends(require_dispatch_read)):
    """Every document filed against this container, driver copies and scans alike."""
    cn = _norm(container_number)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT d.id, d.doc_type, d.stage, d.content_type, d.file_size, d.created_at,
                   dr.name, u.full_name, d.move_id, d.stop_id
              FROM move_documents d
              LEFT JOIN drivers dr ON dr.id = d.uploaded_by_driver
              LEFT JOIN users   u  ON u.id  = d.uploaded_by_user
             WHERE d.tenant_id = %s AND d.container_number = %s
             ORDER BY d.created_at
            """,
            (user["tenant_id"], cn),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"container_number": cn, "documents": [
        {
            "id": str(r[0]),
            "doc_type": r[1],
            "stage": r[2],
            "content_type": r[3],
            "file_size": r[4],
            "created_at": r[5].isoformat() if r[5] else None,
            "source": "driver" if r[6] else ("dispatcher" if r[7] else "unknown"),
            "uploader": r[6] or r[7] or "—",
            "label": _label(r[1], r[6], r[7]),
            "move_id": str(r[8]) if r[8] else None,
            "stop_id": str(r[9]) if r[9] else None,
        }
        for r in rows
    ]}


@router.post("/dispatch/containers/{container_number}/documents")
async def upload_container_document(container_number: str,
                                    file: UploadFile = File(...),
                                    doc_type: str = Form(...),
                                    stage: str = Form(...),
                                    user: dict = Depends(require_dispatch_write)):
    """File a scanned POD/EIR against a container stage, recording who uploaded it."""
    cn = _norm(container_number)
    if doc_type not in DOC_TYPES:
        raise HTTPException(status_code=422, detail=f"doc_type must be one of {DOC_TYPES}")
    if stage not in STAGES:
        raise HTTPException(status_code=422, detail=f"stage must be one of {STAGES}")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="File too large (max 15 MB)")
    ctype = (file.content_type or "image/jpeg").lower()
    if ctype not in CONTENT_TYPES:
        raise HTTPException(status_code=422, detail="Only JPEG, PNG or PDF files are accepted")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    dest = DOCS_DIR / user["tenant_id"] / "containers" / cn / f"{stage}-{doc_type}-{ts}{CONTENT_TYPES[ctype]}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)

    conn = get_db()
    try:
        cur = conn.cursor()
        # Label from full_name so the POST response matches what the GET will return.
        cur.execute("SELECT full_name FROM users WHERE id = %s", (user["sub"],))
        row = cur.fetchone()
        uploader = (row[0] if row and row[0] else user.get("email"))
        # move_id/stop_id stay NULL: a scan must outlive deletion of any move, and
        # move_documents.move_id cascades on delete.
        cur.execute(
            """
            INSERT INTO move_documents (tenant_id, container_number, stage, doc_type,
                                        file_path, content_type, file_size, uploaded_by_user)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id, created_at
            """,
            (user["tenant_id"], cn, stage, doc_type, str(dest), ctype, len(content), user["sub"]),
        )
        doc = cur.fetchone()
        audit(conn, user["tenant_id"], user["sub"], "dispatch_upload_document",
              "move_documents", str(doc[0]),
              {"container_number": cn, "stage": stage, "doc_type": doc_type,
               "content_type": ctype, "file_size": len(content),
               "filename": file.filename})
        conn.commit()
    finally:
        conn.close()

    return {"id": str(doc[0]), "doc_type": doc_type, "stage": stage, "content_type": ctype,
            "file_size": len(content), "created_at": str(doc[1]),
            "source": "dispatcher", "uploader": uploader,
            "label": _label(doc_type, None, uploader)}


@router.get("/dispatch/containers/{container_number}/document-log")
def container_document_log(container_number: str,
                           user: dict = Depends(require_dispatch_read)):
    """Upload history for a container: who filed what, and when."""
    cn = _norm(container_number)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT a.created_at, a.action, a.details, u.full_name, dr.name
              FROM audit_log a
              LEFT JOIN users u ON u.id = a.user_id
              LEFT JOIN move_documents d ON d.id = a.resource_id
              LEFT JOIN drivers dr ON dr.id = d.uploaded_by_driver
             WHERE a.tenant_id = %s
               AND a.resource = 'move_documents'
               AND a.details->>'container_number' = %s
             ORDER BY a.created_at DESC
             LIMIT 100
            """,
            (user["tenant_id"], cn),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {"container_number": cn, "entries": [
        {
            "at": r[0].isoformat() if r[0] else None,
            "action": r[1],
            "details": r[2],
            "by": r[3] or r[4] or "—",
        }
        for r in rows
    ]}
