"""HTTP surface for zone OCR.

Registered onto the ocr_api app by two lines in ocr_api/api/main.py. The route bodies live
here, in the bind-mounted shared/ directory, rather than in the baked image: that way the
image is rebuilt once (to add tesseract) and every subsequent change to this feature ships
with `docker restart tms-ocr-api`.

Every handler is a plain `def`, not `async def`. Tesseract and the call to Lemonade both
block, and inside an async handler they would stall the whole event loop - including the
document list the reviewer is scrolling. Plain `def` puts them on FastAPI's threadpool.
"""
import json
import logging
import time
from typing import Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from shared import zone_ocr
from shared.zone_ocr import (
    ZoneError,
    get_conn,
    load_templates,
    location_for_job,
    validate_location,
    ocr_region,
    ocr_regions,
    recompute_template,
    record_sample,
    tenant_for_job,
    validate_field_name,
    validate_rect,
)

logger = logging.getLogger(__name__)


class Rect(BaseModel):
    x: float
    y: float
    w: float
    h: float


class OcrRegionRequest(BaseModel):
    field_name: str
    rect: Rect
    # The issuer, which is what a template is keyed on. document_type is accepted for
    # older callers but is no longer what the zone is filed under.
    location: Optional[str] = None
    document_type: Optional[str] = None
    page_number: int = 1
    save_sample: bool = True


class ApplyZonesRequest(BaseModel):
    location: Optional[str] = None
    document_type: Optional[str] = None
    page_number: int = 1
    fields: Optional[list[str]] = None
    llm_budget: int = zone_ocr.DEFAULT_LLM_BUDGET


class SaveZoneRequest(BaseModel):
    location: str
    field_name: str
    rect: Rect
    job_id: Optional[str] = None
    page_number: int = 1
    ocr_text: Optional[str] = None
    engine: Optional[str] = None
    confidence: Optional[float] = None


class FinalizeRequest(BaseModel):
    values: dict


class ClassificationLabelRequest(BaseModel):
    """What a reviewer decided about a document. Any subset of the axes."""
    location: Optional[str] = None
    equipment: Optional[str] = None
    direction: Optional[str] = None
    load_state: Optional[str] = None
    doc_class: Optional[str] = None
    # Free text, for the scanned business paperwork that does not fit any fixed list.
    custom_label: Optional[str] = None
    apply_to_document: bool = True


class CompleteRequest(BaseModel):
    confirm: str


class BackfillRequest(BaseModel):
    use_vision: bool = False
    only_empty: bool = True
    limit: Optional[int] = Field(default=None, ge=1, le=5000)
    # Floor for an unattended write. A document type can span several physical layouts, and
    # a template aimed at the wrong one still reads something; a junk value in the review
    # queue costs more than an empty field.
    min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    # Report what would be written, without writing it.
    dry_run: bool = False


def register_zone_routes(app, get_current_customer):
    """Attach every zone endpoint to `app`."""

    def _resolve_location(conn, job_id: str, supplied: Optional[str]) -> str:
        """Prefer what the reviewer currently has selected over what the DB still says."""
        candidate = supplied or location_for_job(conn, job_id)
        return validate_location(candidate)

    # ---------------------------------------------------------------- read one rectangle

    @app.post("/api/v1/documents/{job_id}/ocr-region")
    def ocr_region_endpoint(
        job_id: str,
        request: OcrRegionRequest,
        customer_id: str = Depends(get_current_customer),
    ):
        """OCR one rectangle and remember it as training signal for this document type."""
        started = time.monotonic()
        try:
            field_name = validate_field_name(request.field_name)
            rect = validate_rect(request.rect.model_dump())
            result = ocr_region(job_id, field_name, rect, request.page_number)
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        # Reading a box always works. Saving it as a reusable template needs a real document
        # type, so those two outcomes are reported separately rather than failing the read.
        sample_id, template, template_note = None, None, None
        if request.save_sample:
            # A failure to record training signal must not lose the reading the user is
            # waiting for, so this is best-effort.
            conn = None
            try:
                conn = get_conn()
                location = _resolve_location(conn, job_id, request.location)
                tenant_id = tenant_for_job(conn, job_id)
                sample_id = record_sample(
                    conn, tenant_id, location, field_name, job_id, rect,
                    request.page_number, result["raw_text"], result["engine"],
                    result["confidence"],
                )
                template = recompute_template(
                    conn, tenant_id, location, field_name, request.page_number,
                    (result["page_width_pt"], result["page_height_pt"]),
                )
                conn.commit()
            except ZoneError as exc:
                # An unsaveable doc type (e.g. still "unknown") is not a failed read.
                template_note = str(exc)
                logger.info("zone not saved for %s/%s: %s", job_id, field_name, exc)
            except Exception as exc:
                template_note = "could not be saved"
                logger.warning("zone sample not saved for %s: %s", job_id, exc)
                if conn:
                    conn.rollback()
            finally:
                if conn:
                    conn.close()

        result["sample_id"] = sample_id
        result["template"] = template
        result["template_saved"] = template is not None
        result["template_note"] = template_note
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result

    # ------------------------------------------------------------- read every known zone

    @app.post("/api/v1/documents/{job_id}/apply-zones")
    def apply_zones_endpoint(
        job_id: str,
        request: ApplyZonesRequest,
        customer_id: str = Depends(get_current_customer),
    ):
        """Read every template zone for this document type in a single page render.

        Deliberately side-effect free: nothing is written, so the UI can call this on every
        modal open and every document-type change without worrying about racing a save.
        """
        started = time.monotonic()
        conn = None
        try:
            conn = get_conn()
            location = _resolve_location(conn, job_id, request.location)
            tenant_id = tenant_for_job(conn, job_id)
            templates = load_templates(conn, tenant_id, location, request.page_number)
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        finally:
            if conn:
                conn.close()

        if request.fields:
            wanted = set(request.fields)
            templates = {k: v for k, v in templates.items() if k in wanted}

        if not templates:
            return {"location": location, "page_number": request.page_number,
                    "results": {}, "elapsed_ms": 0}

        rects = {name: {k: t[k] for k in ("x", "y", "w", "h")}
                 for name, t in templates.items()}
        try:
            results = ocr_regions(job_id, rects, request.page_number, request.llm_budget)
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        for name, r in results.items():
            r["sample_count"] = templates[name]["sample_count"]

        return {
            "location": location,
            "page_number": request.page_number,
            "results": results,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    # ----------------------------------------------------------------------- template CRUD

    @app.get("/api/v1/zones/{location}")
    def list_zones(location: str, page_number: int = 1,
                   customer_id: str = Depends(get_current_customer)):
        """Template rectangles for a document type, for drawing the overlay."""
        conn = None
        try:
            location = validate_location(location)
            conn = get_conn()
            templates = load_templates(conn, zone_ocr.DEFAULT_TENANT_ID,
                                       location, page_number)
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        finally:
            if conn:
                conn.close()

        return {
            "location": location,
            "page_number": page_number,
            "zones": [{"field_name": name, **t} for name, t in templates.items()],
        }

    @app.post("/api/v1/zones")
    def save_zone(request: SaveZoneRequest,
                  customer_id: str = Depends(get_current_customer)):
        """Record a rectangle and recompute its template. For seeding and scripted import."""
        conn = None
        try:
            location = validate_location(request.location)
            field_name = validate_field_name(request.field_name)
            rect = validate_rect(request.rect.model_dump())

            conn = get_conn()
            tenant_id = (tenant_for_job(conn, request.job_id) if request.job_id
                         else zone_ocr.DEFAULT_TENANT_ID)
            sample_id = record_sample(
                conn, tenant_id, location, field_name, request.job_id, rect,
                request.page_number, request.ocr_text, request.engine, request.confidence,
            )
            template = recompute_template(conn, tenant_id, location, field_name,
                                          request.page_number)
            conn.commit()
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        finally:
            if conn:
                conn.close()

        return {"success": True, "sample_id": sample_id, "template": template}

    @app.delete("/api/v1/zones/{location}/{field_name}")
    def delete_zone(location: str, field_name: str, page_number: int = 1,
                    customer_id: str = Depends(get_current_customer)):
        """Forget a zone.

        Samples are soft-deleted as well as the template, otherwise the next recompute would
        rebuild the very thing the user just cleared.
        """
        conn = None
        try:
            location = validate_location(location)
            field_name = validate_field_name(field_name)

            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ocr_zone_samples SET deleted_at = now()
                     WHERE tenant_id = %s AND location = %s
                       AND field_name = %s AND page_number = %s AND deleted_at IS NULL
                    """,
                    (zone_ocr.DEFAULT_TENANT_ID, location, field_name, page_number),
                )
                archived = cur.rowcount
                cur.execute(
                    """
                    DELETE FROM ocr_zone_templates
                     WHERE tenant_id = %s AND location = %s
                       AND field_name = %s AND page_number = %s
                    """,
                    (zone_ocr.DEFAULT_TENANT_ID, location, field_name, page_number),
                )
                deleted = cur.rowcount
            conn.commit()
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        finally:
            if conn:
                conn.close()

        return {"success": True, "deleted_template": bool(deleted),
                "archived_samples": archived}

    # -------------------------------------------------------------- per-document overlay

    @app.get("/api/v1/documents/{job_id}/zones")
    def document_zones(job_id: str, customer_id: str = Depends(get_current_customer)):
        """The rectangles actually drawn on THIS document, newest per field."""
        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (field_name)
                           field_name, x, y, w, h, page_number, ocr_text, engine, confidence
                      FROM ocr_zone_samples
                     WHERE job_id = %s AND deleted_at IS NULL
                     ORDER BY field_name, created_at DESC
                    """,
                    (job_id,),
                )
                rows = cur.fetchall()
        finally:
            if conn:
                conn.close()

        return {"job_id": job_id, "zones": [
            {"field_name": r[0], "x": r[1], "y": r[2], "w": r[3], "h": r[4],
             "page_number": r[5], "ocr_text": r[6], "engine": r[7], "confidence": r[8]}
            for r in rows
        ]}

    @app.post("/api/v1/documents/{job_id}/zone-samples/finalize")
    def finalize_samples(job_id: str, request: FinalizeRequest,
                         customer_id: str = Depends(get_current_customer)):
        """Record what the human actually kept for each drawn box.

        Called just before the document is saved. This is what later lets the training corpus
        be filtered down to the readings a person accepted rather than merely saw.
        """
        conn = None
        updated = 0
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                for field_name, value in (request.values or {}).items():
                    try:
                        validate_field_name(field_name)
                    except ZoneError:
                        continue
                    cur.execute(
                        """
                        UPDATE ocr_zone_samples SET final_value = %s
                         WHERE job_id = %s AND field_name = %s AND deleted_at IS NULL
                        """,
                        (value, job_id, field_name),
                    )
                    updated += cur.rowcount
            conn.commit()
        finally:
            if conn:
                conn.close()

        return {"success": True, "updated": updated}

    # ------------------------------------------------------------------- classification

    @app.get("/api/v1/documents/{job_id}/classify")
    def classify_document(job_id: str, customer_id: str = Depends(get_current_customer)):
        """What the classifier thinks this document is, and which documents told it so."""
        from shared.doc_classifier import classify, transaction_label

        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT ocr_text, location, equipment, direction, load_state,
                           doc_class, custom_label, needs_manual_review
                      FROM ocr_documents WHERE job_id = %s
                """, (job_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document not found")
                result = classify(conn, row[0])
        finally:
            if conn:
                conn.close()

        # What is already recorded on the document wins over a fresh prediction: it may have
        # been set by a human, and the page should not silently disagree with itself.
        current = {"location": row[1], "equipment": row[2], "direction": row[3],
                   "load_state": row[4], "doc_class": row[5], "custom_label": row[6],
                   "needs_manual_review": row[7]}
        result["current"] = current
        result["transaction_label"] = transaction_label(
            current["equipment"] or result["equipment"],
            current["direction"] or result["direction"],
            current["load_state"] or result["load_state"])
        return result

    @app.post("/api/v1/documents/{job_id}/classification")
    def save_classification(job_id: str, request: ClassificationLabelRequest,
                            customer_id: str = Depends(get_current_customer)):
        """Record a reviewer's decision, and teach the classifier from it.

        This is the training loop: the correction a person makes on one document is what the
        next document of the same form is classified by.
        """
        from shared.doc_classifier import derive_document_type

        conn = None
        try:
            conn = get_conn()
            tenant_id = tenant_for_job(conn, job_id)

            with conn.cursor() as cur:
                cur.execute("SELECT document_type FROM ocr_documents WHERE job_id = %s",
                            (job_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document not found")
                existing_type = row[0]

                # Supersede this reviewer's previous answer on the same document rather than
                # accumulating contradictory labels.
                cur.execute("""
                    UPDATE ocr_classification_labels SET deleted_at = now()
                     WHERE job_id = %s AND source = 'human' AND deleted_at IS NULL
                """, (job_id,))

                cur.execute("""
                    INSERT INTO ocr_classification_labels
                           (tenant_id, job_id, location, equipment, direction,
                            load_state, doc_class, custom_label, source)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'human')
                    RETURNING id
                """, (tenant_id, job_id, request.location, request.equipment,
                      request.direction, request.load_state, request.doc_class,
                      request.custom_label))
                label_id = str(cur.fetchone()[0])

                derived = None
                if request.apply_to_document:
                    derived = derive_document_type(
                        request.doc_class, request.equipment, request.direction,
                        request.load_state, fallback=existing_type)
                    # status is never touched here - trigger_create_invoice_from_eir fires on
                    # it, and classifying a document is not the same as verifying it.
                    cur.execute("""
                        UPDATE ocr_documents
                           SET location = %s, equipment = %s, direction = %s,
                               load_state = %s, doc_class = %s, custom_label = %s,
                               document_type = COALESCE(%s, document_type),
                               classification_confidence = 1.0,
                               needs_manual_review = false
                         WHERE job_id = %s
                    """, (request.location, request.equipment, request.direction,
                          request.load_state, request.doc_class, request.custom_label,
                          derived, job_id))
            conn.commit()
        finally:
            if conn:
                conn.close()

        return {"success": True, "label_id": label_id, "document_type": derived}

    @app.get("/api/v1/classification/vocabulary")
    def classification_vocabulary(customer_id: str = Depends(get_current_customer)):
        """Every value seen so far, so the UI can offer them without a hardcoded list.

        Locations are open-ended on purpose - a new terminal should not need a migration.
        """
        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT location, count(*) FROM ocr_classification_labels
                     WHERE location IS NOT NULL AND deleted_at IS NULL
                     GROUP BY 1 ORDER BY 2 DESC
                """)
                locations = [{"value": r[0], "count": r[1]} for r in cur.fetchall()]
                cur.execute("""
                    SELECT custom_label, count(*) FROM ocr_classification_labels
                     WHERE custom_label IS NOT NULL AND deleted_at IS NULL
                     GROUP BY 1 ORDER BY 2 DESC LIMIT 50
                """)
                custom = [{"value": r[0], "count": r[1]} for r in cur.fetchall()]
                cur.execute("""
                    SELECT count(*) FILTER (WHERE source = 'human'),
                           count(*) FILTER (WHERE source = 'seed')
                      FROM ocr_classification_labels WHERE deleted_at IS NULL
                """)
                human, seed = cur.fetchone()
        finally:
            if conn:
                conn.close()

        return {
            "locations": locations,
            "custom_labels": custom,
            "equipment": ["container", "chassis"],
            "direction": ["in", "out"],
            "load_state": ["empty", "full"],
            "doc_class": ["eir", "pod", "invoice", "receipt", "scale_ticket",
                          "rate_confirmation", "load_confirmation", "appointment",
                          "business_other", "unknown"],
            "labels": {"human": human, "seed": seed},
        }

    @app.post("/api/v1/documents/{job_id}/complete")
    def mark_complete(job_id: str, request: CompleteRequest,
                      customer_id: str = Depends(get_current_customer)):
        """Mark a document a source of truth.

        The typed word is checked here as well as in the browser: this sets status='verified',
        which fires trigger_create_invoice_from_eir and raises an invoice for container EIRs,
        so it is not something that should be reachable by a malformed request.
        """
        if (request.confirm or "").strip().lower() != "complete":
            raise HTTPException(status_code=422,
                                detail="type the word 'complete' to confirm")
        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE ocr_documents
                       SET completed_at = now(), status = 'verified',
                           needs_manual_review = false
                     WHERE job_id = %s
                 RETURNING document_type, completed_at
                """, (job_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document not found")
            conn.commit()
        finally:
            if conn:
                conn.close()

        return {"success": True, "job_id": job_id, "document_type": row[0],
                "completed_at": row[1].isoformat() if row[1] else None}

    # ------------------------------------------------------------------------- backfill

    @app.post("/api/v1/zones/{location}/backfill")
    def start_backfill(location: str, request: BackfillRequest,
                       customer_id: str = Depends(get_current_customer)):
        """Apply this type's templates across every document already in the queue."""
        conn = None
        try:
            location = validate_location(location)
            conn = get_conn()

            templates = load_templates(conn, zone_ocr.DEFAULT_TENANT_ID, location)
            if not templates:
                raise HTTPException(
                    status_code=422,
                    detail=f"no zone templates defined for {location}",
                )

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT count(*) FROM ocr_documents
                     WHERE tenant_id = %s AND location = %s
                    """,
                    (zone_ocr.DEFAULT_TENANT_ID, location),
                )
                total = cur.fetchone()[0]
                if request.limit:
                    total = min(total, request.limit)

                cur.execute(
                    """
                    INSERT INTO ocr_zone_backfill_runs
                           (tenant_id, document_type, status, total, options)
                    VALUES (%s, %s, 'queued', %s, %s::jsonb)
                    RETURNING id
                    """,
                    (zone_ocr.DEFAULT_TENANT_ID, location, total,
                     json.dumps({
                         "use_vision": request.use_vision,
                         "only_empty": request.only_empty,
                         "limit": request.limit,
                         "min_confidence": request.min_confidence,
                         "dry_run": request.dry_run,
                     })),
                )
                run_id = str(cur.fetchone()[0])
            conn.commit()
        except ZoneError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        finally:
            if conn:
                conn.close()

        from api.celery_app import celery_app
        celery_app.send_task("tasks.backfill_zones", args=[run_id])

        return {"run_id": run_id, "total": total, "location": location}

    @app.get("/api/v1/zones/backfill/{run_id}")
    def backfill_status(run_id: str, customer_id: str = Depends(get_current_customer)):
        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT document_type, status, total, processed, fields_written,
                           error, started_at, finished_at, options
                      FROM ocr_zone_backfill_runs WHERE id = %s
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
        finally:
            if conn:
                conn.close()

        if not row:
            raise HTTPException(status_code=404, detail="run not found")

        options = row[8] or {}
        return {
            "run_id": run_id, "document_type": row[0], "status": row[1],
            "total": row[2], "processed": row[3], "fields_written": row[4],
            "error": row[5],
            "started_at": row[6].isoformat() if row[6] else None,
            "finished_at": row[7].isoformat() if row[7] else None,
            "dry_run": bool(options.get("dry_run")),
            "skipped_low_confidence": options.get("skipped_low_confidence"),
            "preview": options.get("preview") or [],
        }

    @app.post("/api/v1/zones/backfill/{run_id}/cancel")
    def cancel_backfill(run_id: str, customer_id: str = Depends(get_current_customer)):
        """Ask a run to stop. The task checks this between documents."""
        conn = None
        try:
            conn = get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ocr_zone_backfill_runs
                       SET status = 'cancelled', finished_at = now()
                     WHERE id = %s AND status IN ('queued', 'running')
                    """,
                    (run_id,),
                )
                changed = cur.rowcount
            conn.commit()
        finally:
            if conn:
                conn.close()

        return {"success": bool(changed)}
