"""Pipeline status and OCR re-run endpoints for the review page.

The review UI had no view of the pipeline behind it: whether the worker was alive, how
deep the queue was, whether the inbox watcher was keeping up. Documents could sit stuck
for months (they did - see the psycopg2 incident) with nothing on screen to say so.
"""
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from shared import zone_ocr
from shared.ocr_engines import OCR_TYPES, SCOPE_BASE_WHERE, SCOPES, UNLIMITED_OCR_API_BASE
from shared.zone_ocr import get_conn

logger = logging.getLogger(__name__)

INBOX_DIR = Path(os.getenv("OCR_INBOX_DIR", "/data/ocr/pending"))
INBOX_LEDGER = Path(os.getenv("OCR_INBOX_LEDGER", "/data/ocr/inbox-state/inbox-ledger.jsonl"))
INBOX_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp"}


class ReprocessRequest(BaseModel):
    ocr_type: str
    overwrite_fields: bool = False
    force: bool = False


class BulkReprocessRequest(BaseModel):
    ocr_type: str
    scope: str
    limit: Optional[int] = Field(default=None, ge=1)


def _check_type(ocr_type: str) -> None:
    if ocr_type not in OCR_TYPES:
        raise HTTPException(status_code=422, detail=f"unknown OCR type: {ocr_type}")


def _inbox_status() -> dict:
    """What the tms-ocr watcher has done with the scans dropped in pending/."""
    seen, by_status, last_at = set(), {}, None
    try:
        for line in INBOX_LEDGER.read_text().splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            seen.add((e["name"], e["size"], e["mtime_ns"]))
            by_status[e["status"]] = by_status.get(e["status"], 0) + 1
            last_at = e["at"]
    except FileNotFoundError:
        pass

    files = waiting = 0
    for p in INBOX_DIR.iterdir():
        if p.suffix.lower() in INBOX_EXTS and not p.name.startswith((".", "~$")) and p.is_file():
            files += 1
            st = p.stat()
            if (p.name, st.st_size, st.st_mtime_ns) not in seen:
                waiting += 1
    return {"files": files, "waiting": waiting, "ledger": by_status, "last_activity": last_at}


def _engine_health() -> dict:
    import httpx

    out = {}
    for key, base in (("vision", zone_ocr.LEMONADE_API_BASE),
                      ("unlimited_ocr2", UNLIMITED_OCR_API_BASE)):
        if not base:
            continue
        try:
            r = httpx.get(f"{base.rstrip('/')}/models", timeout=2.0)
            out[key] = {"online": r.status_code == 200}
        except Exception as exc:
            out[key] = {"online": False, "error": type(exc).__name__}
    return out


def _worker_status(celery_app) -> dict:
    import redis

    out = {"online": False, "workers": 0, "active": [], "queued": None}
    try:
        r = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"),
                                 socket_timeout=2)
        out["queued"] = r.llen("celery")
    except Exception as exc:
        out["queue_error"] = str(exc)
    try:
        active = celery_app.control.inspect(timeout=1.0).active() or {}
        out["online"] = bool(active)
        out["workers"] = len(active)
        for tasks in active.values():
            for t in tasks:
                out["active"].append({
                    "task": t.get("name"),
                    "arg": (t.get("args") or [None])[0],
                    "started": datetime.fromtimestamp(t["time_start"], timezone.utc).isoformat()
                    if t.get("time_start") else None,
                })
    except Exception as exc:
        out["error"] = str(exc)
    return out


def register_pipeline_routes(app, get_current_customer):

    @app.get("/api/v1/pipeline/status")
    def pipeline_status(customer_id: str = Depends(get_current_customer)):
        from api.celery_app import celery_app

        tenant = zone_ocr.DEFAULT_TENANT_ID
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status, count(*) FROM ocr_documents WHERE tenant_id = %s GROUP BY 1",
                    (tenant,),
                )
                by_status = dict(cur.fetchall())
                cur.execute(
                    """
                    SELECT count(*) FILTER (WHERE created_at > now() - interval '24 hours'),
                           count(*) FILTER (WHERE processed_at > now() - interval '24 hours'),
                           max(processed_at)
                      FROM ocr_documents WHERE tenant_id = %s
                    """,
                    (tenant,),
                )
                added_24h, processed_24h, last_processed = cur.fetchone()

                scopes = {}
                for key, s in SCOPES.items():
                    cur.execute(
                        f"SELECT count(*) FROM ocr_documents WHERE {SCOPE_BASE_WHERE} AND {s['where']}",
                        (tenant,),
                    )
                    scopes[key] = {"label": s["label"], "description": s["description"],
                                   "count": cur.fetchone()[0]}

                cur.execute(
                    """
                    SELECT job_id, filename, status, error_message, updated_at
                      FROM ocr_documents
                     WHERE tenant_id = %s AND error_message IS NOT NULL
                       AND status NOT IN ('verified', 'completed')
                     ORDER BY updated_at DESC LIMIT 8
                    """,
                    (tenant,),
                )
                failures = [{"job_id": r[0], "filename": r[1], "status": r[2],
                             "error": (r[3] or "")[:300], "at": r[4].isoformat()}
                            for r in cur.fetchall()]

                cur.execute(
                    """
                    SELECT id, ocr_type, scope, status, total, processed, changed, errors,
                           error, created_at, finished_at
                      FROM ocr_reprocess_runs WHERE tenant_id = %s
                     ORDER BY created_at DESC LIMIT 8
                    """,
                    (tenant,),
                )
                runs = [_run_row(r) for r in cur.fetchall()]

                cur.execute(
                    """
                    SELECT document_type, status, total, processed
                      FROM ocr_zone_backfill_runs
                     WHERE tenant_id = %s AND status IN ('queued', 'running')
                    """,
                    (tenant,),
                )
                backfills = [{"document_type": r[0], "status": r[1], "total": r[2],
                              "processed": r[3]} for r in cur.fetchall()]
        finally:
            conn.close()

        try:
            inbox = _inbox_status()
        except Exception as exc:
            inbox = {"error": str(exc)}

        return {
            "documents": {
                "by_status": by_status,
                "total": sum(by_status.values()),
                "added_24h": added_24h,
                "processed_24h": processed_24h,
                "last_processed": last_processed.isoformat() if last_processed else None,
            },
            "scopes": scopes,
            "worker": _worker_status(celery_app),
            "inbox": inbox,
            "engines": _engine_health(),
            "recent_failures": failures,
            "runs": runs,
            "zone_backfills": backfills,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/api/v1/ocr-types")
    def ocr_types(customer_id: str = Depends(get_current_customer)):
        return {
            "types": [{"value": k, **v} for k, v in OCR_TYPES.items()],
            "scopes": [{"value": k, "label": v["label"], "description": v["description"]}
                       for k, v in SCOPES.items()],
        }

    @app.post("/api/v1/documents/{job_id}/reprocess")
    def reprocess_document(job_id: str, request: ReprocessRequest,
                           customer_id: str = Depends(get_current_customer)):
        """Queue one document for a re-run. Poll /api/v1/tasks/{task_id} for the result."""
        from api.celery_app import celery_app

        _check_type(request.ocr_type)
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT status, completed_at FROM ocr_documents WHERE job_id = %s",
                            (job_id,))
                row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        if (row[0] in ("verified", "completed") or row[1]) and not request.force:
            raise HTTPException(
                status_code=409,
                detail=f"document is {row[0]}; re-running replaces its reviewed text",
            )

        task = celery_app.send_task(
            "tasks.reprocess_document",
            args=[job_id, request.ocr_type, request.overwrite_fields, request.force],
        )
        return {"task_id": task.id, "job_id": job_id, "ocr_type": request.ocr_type}

    @app.get("/api/v1/tasks/{task_id}")
    def task_status(task_id: str, customer_id: str = Depends(get_current_customer)):
        from celery.result import AsyncResult
        from api.celery_app import celery_app

        res = AsyncResult(task_id, app=celery_app)
        out = {"task_id": task_id, "state": res.state}
        if res.state == "SUCCESS":
            out["result"] = res.result
        elif res.state == "FAILURE":
            out["error"] = str(res.result)
        return out

    @app.post("/api/v1/reprocess")
    def start_bulk_reprocess(request: BulkReprocessRequest,
                             customer_id: str = Depends(get_current_customer)):
        from api.celery_app import celery_app

        _check_type(request.ocr_type)
        if request.scope not in SCOPES:
            raise HTTPException(status_code=422, detail=f"unknown scope: {request.scope}")

        tenant = zone_ocr.DEFAULT_TENANT_ID
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT count(*) FROM ocr_reprocess_runs
                     WHERE tenant_id = %s AND status IN ('queued', 'running')
                    """,
                    (tenant,),
                )
                if cur.fetchone()[0]:
                    raise HTTPException(
                        status_code=409,
                        detail="a re-run is already in progress; cancel it or wait for it to finish",
                    )
                cur.execute(
                    f"SELECT count(*) FROM ocr_documents "
                    f"WHERE {SCOPE_BASE_WHERE} AND {SCOPES[request.scope]['where']}",
                    (tenant,),
                )
                total = cur.fetchone()[0]
                if request.limit:
                    total = min(total, request.limit)
                cur.execute(
                    """
                    INSERT INTO ocr_reprocess_runs (tenant_id, ocr_type, scope, total, options)
                    VALUES (%s, %s, %s, %s, %s::jsonb) RETURNING id
                    """,
                    (tenant, request.ocr_type, request.scope, total,
                     json.dumps({"limit": request.limit})),
                )
                run_id = str(cur.fetchone()[0])
            conn.commit()
        finally:
            conn.close()

        celery_app.send_task("tasks.reprocess_run", args=[run_id])
        return {"run_id": run_id, "total": total}

    @app.get("/api/v1/reprocess/{run_id}")
    def bulk_reprocess_status(run_id: str, customer_id: str = Depends(get_current_customer)):
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, ocr_type, scope, status, total, processed, changed, errors,
                           error, created_at, finished_at
                      FROM ocr_reprocess_runs WHERE id = %s
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="run not found")
        return _run_row(row)

    @app.post("/api/v1/reprocess/{run_id}/cancel")
    def cancel_bulk_reprocess(run_id: str, customer_id: str = Depends(get_current_customer)):
        """Ask a run to stop. The task checks this between documents."""
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ocr_reprocess_runs SET status = 'cancelled', finished_at = now()
                     WHERE id = %s AND status IN ('queued', 'running')
                    """,
                    (run_id,),
                )
                changed = cur.rowcount
            conn.commit()
        finally:
            conn.close()
        return {"success": bool(changed)}


def _run_row(r) -> dict:
    return {
        "run_id": str(r[0]), "ocr_type": r[1],
        "ocr_type_label": OCR_TYPES.get(r[1], {}).get("label", r[1]),
        "scope": r[2], "scope_label": SCOPES.get(r[2], {}).get("label", r[2]),
        "status": r[3], "total": r[4], "processed": r[5], "changed": r[6], "errors": r[7],
        "error": r[8],
        "created_at": r[9].isoformat() if r[9] else None,
        "finished_at": r[10].isoformat() if r[10] else None,
    }
