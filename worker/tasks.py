"""OCR processing tasks for Celery worker."""
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from celery import Task
from celery_app import celery_app
from processor import OCRProcessor

logger = logging.getLogger(__name__)


class CallbackTask(Task):
    """Task with callback support for status updates."""

    def on_success(self, retval, task_id, args, kwargs):
        """Called on task success."""
        logger.info(f"Task {task_id} succeeded with result: {retval}")

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Called on task failure."""
        logger.error(f"Task {task_id} failed: {exc}")


@celery_app.task(
    bind=True,
    base=CallbackTask,
    max_retries=3,
    default_retry_delay=60,
    autoretry_for=(Exception,),
    retry_backoff=True,
)
def process_document(self, job_id: str, customer_id: str, file_path: str) -> dict:
    """
    Main OCR processing task.

    Args:
        job_id: Unique job identifier
        customer_id: Customer identifier for Supabase routing
        file_path: Path to the document file

    Returns:
        dict with processing results
    """
    from shared.supabase_client import SupabaseClientFactory
    from shared.storage import get_storage

    logger.info(f"Processing job {job_id} for customer {customer_id}")

    # Initialize customer clients if not already done
    try:
        init_customer_clients()
    except Exception:
        pass  # Already initialized

    # Get customer Supabase client
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Update status to processing
    supabase.table("ocr_documents").update({"status": "processing"}).eq("job_id", job_id).execute()

    try:
        # Process the document
        processor = OCRProcessor()
        result = processor.process(job_id, file_path)

        # Overlay zone readings on the regex extractor's output. For a document type someone
        # has drawn boxes for, a rectangle placed on this exact layout beats a regex sweeping
        # the whole page; fields with no zone are left as the extractor found them.
        # Applied after classification below would be neater, but the zone pass needs the
        # issuer and classification needs the text, so the issuer is read from the row the
        # previous run left - or, on a first pass, filled in by the classification step and
        # applied on the next. Zones key on the issuer because it is the layout.
        from shared.zone_ocr import location_for_job, merge_zone_fields
        from shared.zone_ocr import get_conn as _zc
        _c = _zc()
        try:
            _loc = location_for_job(_c, job_id)
        finally:
            _c.close()
        result["extracted_fields"] = merge_zone_fields(
            result["extracted_fields"], job_id, _loc, file_path
        )

        # Classify on the axes the operation actually uses - who issued the paper, and what
        # the transaction was. The keyword classifier that produced result["document_type"]
        # scores about 20% on known-good labels; nearest neighbour over the text scores
        # 99.7% on issuer, so its answer wins whenever it is confident.
        classification = {}
        try:
            from shared.doc_classifier import classify, derive_document_type
            from shared.zone_ocr import get_conn as _get_conn
            _conn = _get_conn()
            try:
                c = classify(_conn, result["ocr_text"])
            finally:
                _conn.close()

            if c.get("auto_apply"):
                classification = {
                    "location": c["location"], "equipment": c["equipment"],
                    "direction": c["direction"], "load_state": c["load_state"],
                    "doc_class": c["doc_class"],
                    "classification_confidence": c["confidence"],
                    "needs_manual_review": False,
                }
                derived = derive_document_type(
                    c["doc_class"], c["equipment"], c["direction"], c["load_state"],
                    fallback=result["document_type"])
                if derived:
                    result["document_type"] = derived
            else:
                # Not similar enough to anything on file: a new form, or not freight
                # paperwork at all. Keep the keyword guess and put it in front of a human.
                classification = {
                    "classification_confidence": c.get("confidence", 0.0),
                    "needs_manual_review": True,
                }
        except Exception as exc:
            logger.warning("classification skipped for %s: %s", job_id, exc)

        # Update with results.
        # "ocr" not "completed": the ocr_documents status CHECK constraint accepts
        # pending/queued/processing/ocr/verified/failed/review, and a document is not
        # complete until a human has reviewed it anyway.
        update_data = {
            "status": "ocr",
            "document_type": result["document_type"],
            "ocr_text": result["ocr_text"],
            "page_count": result["page_count"],
            "confidence_score": result["confidence_score"],
            "processed_at": datetime.utcnow().isoformat(),
        }
        update_data.update(classification)
        supabase.table("ocr_documents").update(update_data).eq("job_id", job_id).execute()

        # Insert extracted fields
        if result["extracted_fields"]:
            fields_to_insert = [
                {
                    "document_id": get_document_id(supabase, job_id),
                    "field_name": field["name"],
                    "field_value": field["value"],
                    "confidence": field["confidence"],
                    "page_number": field.get("page"),
                    "bbox": field.get("bbox"),
                }
                for field in result["extracted_fields"]
            ]
            supabase.table("ocr_extracted_fields").insert(fields_to_insert).execute()

        # Call webhook if configured
        doc = supabase.table("ocr_documents").select("webhook_url").eq("job_id", job_id).execute()
        if doc.data and doc.data[0].get("webhook_url"):
            call_webhook(doc.data[0]["webhook_url"], result)

        # Move file to processed
        storage = get_storage()
        storage.move_to_processed(file_path, job_id)

        logger.info(f"Job {job_id} completed successfully")
        return result

    except Exception as e:
        logger.error(f"Job {job_id} failed: {e}")

        # Update status to failed
        supabase.table("ocr_documents").update({
            "status": "failed",
            "error_message": str(e),
        }).eq("job_id", job_id).execute()

        # Move file to review
        storage = get_storage()
        storage.move_to_review(file_path, job_id, "failed")

        raise


@celery_app.task(name="tasks.backfill_zones")
def backfill_zones(run_id: str) -> dict:
    """Apply a document type's zone templates across every document already in the queue.

    The review UI only ever sees one document at a time, so a template proved on one gate
    ticket does nothing for the thousand already waiting. This walks them.

    Vision fallback is off by default: Lemonade keeps a single model loaded and this worker
    runs two processes, so escalating every weak crop would serialize the whole run into
    hours. Tesseract-only is roughly a second per document.

    Resumable via last_job_id, and cancellable between documents.
    """
    from shared.zone_ocr import filter_trustworthy, get_conn, load_templates, ocr_regions

    conn = get_conn()
    processed = fields_written = skipped = 0

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tenant_id, document_type, options, processed, fields_written,
                       last_job_id, status
                  FROM ocr_zone_backfill_runs WHERE id = %s
                """,
                (run_id,),
            )
            row = cur.fetchone()
            if not row:
                logger.warning("backfill run %s not found", run_id)
                return {"run_id": run_id, "status": "missing"}

            tenant_id, document_type, options, processed, fields_written, last_job_id, status = row
            if status == "cancelled":
                return {"run_id": run_id, "status": "cancelled"}

            cur.execute(
                """
                UPDATE ocr_zone_backfill_runs
                   SET status = 'running', started_at = COALESCE(started_at, now())
                 WHERE id = %s
                """,
                (run_id,),
            )
        conn.commit()

        options = options or {}
        use_vision = bool(options.get("use_vision"))
        only_empty = options.get("only_empty", True)
        limit = options.get("limit")
        # A bulk write has no human watching it, so it must be conservative. A document type
        # can cover more than one physical layout, and a template aimed at the wrong one
        # still reads *something* - writing that into the review queue is worse than leaving
        # the field empty. Only confident readings that satisfied the field's expected shape
        # (which is what engine == "tesseract"/"vision_llm" already means) are kept.
        min_confidence = float(options.get("min_confidence", 0.75))
        # A template proved on one document is not proof it fits the rest of the type, and a
        # type can span several physical layouts. Dry run reports exactly what would be
        # written, and samples it, so the fit can be judged before touching 1300 records.
        dry_run = bool(options.get("dry_run"))
        preview = []

        # The column is still called document_type; since 010 it carries the issuer,
        # which is what a template is keyed on.
        templates = load_templates(conn, str(tenant_id), document_type)
        if not templates:
            raise RuntimeError(f"no zone templates for {document_type}")
        rects = {n: {k: t[k] for k in ("x", "y", "w", "h")} for n, t in templates.items()}

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, job_id FROM ocr_documents
                 WHERE tenant_id = %s AND location = %s
                   AND (%s IS NULL OR created_at > (
                        SELECT created_at FROM ocr_documents WHERE job_id = %s))
                 ORDER BY created_at
                """,
                (tenant_id, document_type, last_job_id, last_job_id),
            )
            docs = cur.fetchall()
        if limit:
            docs = docs[:max(0, int(limit) - processed)]

        for doc_id, job_id in docs:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM ocr_zone_backfill_runs WHERE id = %s", (run_id,)
                )
                if (cur.fetchone() or ["cancelled"])[0] == "cancelled":
                    logger.info("backfill %s cancelled after %s documents", run_id, processed)
                    return {"run_id": run_id, "status": "cancelled", "processed": processed}

            try:
                results = ocr_regions(
                    job_id, rects, page_number=1,
                    llm_budget=(3 if use_vision else 0),
                )
                # Same gate the ingest hook uses: shape-check the values and drop the whole
                # pass when the layout clearly is not the one the template was drawn on.
                results, dropped_reason = filter_trustworthy(results, expected_fields=rects.keys())
                if dropped_reason:
                    skipped += 1
            except Exception as exc:
                logger.warning("backfill: skipping %s: %s", job_id, exc)
                results = {}

            with conn.cursor() as cur:
                if only_empty:
                    cur.execute(
                        """
                        SELECT field_name FROM ocr_extracted_fields
                         WHERE document_id = %s
                           AND field_value IS NOT NULL AND field_value <> ''
                        """,
                        (doc_id,),
                    )
                    taken = {r[0] for r in cur.fetchall()}
                else:
                    taken = set()

                for field_name, r in results.items():
                    if not r["value"] or field_name in taken:
                        continue
                    # filter_trustworthy already shape-checked these; min_confidence stays
                    # as an extra floor a caller can raise, but is not the primary guard.
                    if r["confidence"] < min_confidence and r["engine"] != "vision_llm":
                        skipped += 1
                        continue

                    fields_written += 1
                    if dry_run:
                        if len(preview) < 40:
                            preview.append({"job_id": job_id, "field": field_name,
                                            "value": r["value"][:80],
                                            "confidence": r["confidence"],
                                            "engine": r["engine"]})
                        continue

                    # Scoped to this one field rather than the wholesale delete the save
                    # endpoints do, so a backfill cannot wipe unrelated extractions.
                    cur.execute(
                        "DELETE FROM ocr_extracted_fields WHERE document_id = %s AND field_name = %s",
                        (doc_id, field_name),
                    )
                    cur.execute(
                        """
                        INSERT INTO ocr_extracted_fields
                               (document_id, field_name, field_value, confidence,
                                page_number, bbox)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                        """,
                        (doc_id, field_name, r["value"], r["confidence"], 1,
                         json.dumps({
                             **r["rect"], "unit": "page_fraction",
                             "source": "zone_backfill", "engine": r["engine"],
                         })),
                    )

            processed += 1
            # Checkpoint periodically rather than per document: the progress bar does not
            # need to be exact, but a killed run does need somewhere to restart from.
            if processed % 10 == 0:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE ocr_zone_backfill_runs
                           SET processed = %s, fields_written = %s, last_job_id = %s
                         WHERE id = %s
                        """,
                        (processed, fields_written, job_id, run_id),
                    )
                conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ocr_zone_backfill_runs
                   SET status = 'done', processed = %s, fields_written = %s,
                       finished_at = now(),
                       options = options || %s::jsonb
                 WHERE id = %s AND status <> 'cancelled'
                """,
                (processed, fields_written,
                 json.dumps({"skipped_low_confidence": skipped, "preview": preview}),
                 run_id),
            )
        conn.commit()
        logger.info("backfill %s done: %s docs, %s fields written, %s low-confidence readings skipped",
                    run_id, processed, fields_written, skipped)
        return {"run_id": run_id, "status": "done", "processed": processed,
                "fields_written": fields_written, "skipped_low_confidence": skipped}

    except Exception as exc:
        logger.error("backfill %s failed: %s", run_id, exc)
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ocr_zone_backfill_runs
                       SET status = 'failed', error = %s, processed = %s,
                           fields_written = %s, finished_at = now()
                     WHERE id = %s
                    """,
                    (str(exc)[:2000], processed, fields_written, run_id),
                )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()


# Celery kills a task at task_time_limit (600s), so a corpus-wide scan cannot be one task -
# it was being killed and redelivered, making progress only in bursts. Instead each run does
# a bounded chunk and re-queues itself, which also keeps memory flat and means a worker
# restart costs at most one chunk.
SCAN_CHUNK = 150


@celery_app.task(name="tasks.scan_auto_boxes", time_limit=1800, soft_time_limit=1740)
def scan_auto_boxes(run_id: str) -> dict:
    """Walk the corpus and record where each field's value sits on the page.

    The point is not to fill in the documents - nothing here is written to
    ocr_extracted_fields. It is to gather evidence: once many documents of one layout agree
    that the container number lives in the same place, that agreement is a zone template.

    Runs entirely in the worker, so it survives anything happening to the session that
    started it, and resumes from last_job_id if the container restarts mid-run.
    """
    import json as _json
    from shared.zone_ocr import get_conn, resolve_document_path, render_page
    from shared.auto_box import detect_fields

    conn = get_conn()
    processed = boxes = errors = 0

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT tenant_id, options, processed, boxes_written, errors, last_job_id, status
                  FROM ocr_scan_runs WHERE id = %s
            """, (run_id,))
            row = cur.fetchone()
            if not row:
                return {"run_id": run_id, "status": "missing"}
            tenant_id, options, processed, boxes, errors, last_job_id, status = row
            if status == "cancelled":
                return {"run_id": run_id, "status": "cancelled"}
            cur.execute("""
                UPDATE ocr_scan_runs
                   SET status = 'running', started_at = COALESCE(started_at, now())
                 WHERE id = %s
            """, (run_id,))
        conn.commit()

        options = options or {}
        limit = options.get("limit")
        redo = bool(options.get("redo"))

        with conn.cursor() as cur:
            cur.execute("""
                SELECT job_id, document_type, location FROM ocr_documents
                 WHERE tenant_id = %s
                   AND (%s IS NULL OR job_id > %s)
                 ORDER BY job_id
            """, (tenant_id, last_job_id, last_job_id))
            docs = cur.fetchall()
        if limit:
            docs = docs[:max(0, int(limit) - processed)]

        remaining_after_chunk = max(0, len(docs) - SCAN_CHUNK)
        with conn.cursor() as cur:
            cur.execute("UPDATE ocr_scan_runs SET total = %s WHERE id = %s",
                        (processed + len(docs), run_id))
        conn.commit()
        docs = docs[:SCAN_CHUNK]

        for job_id, doc_type, location in docs:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM ocr_scan_runs WHERE id = %s", (run_id,))
                if (cur.fetchone() or ["cancelled"])[0] == "cancelled":
                    logger.info("scan %s cancelled after %s documents", run_id, processed)
                    return {"run_id": run_id, "status": "cancelled", "processed": processed}

            try:
                if not redo:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1 FROM ocr_auto_boxes WHERE job_id = %s LIMIT 1",
                                    (job_id,))
                        if cur.fetchone():
                            processed += 1
                            continue

                img = render_page(resolve_document_path(job_id))
                found = detect_fields(img)

                with conn.cursor() as cur:
                    for field, r in found.items():
                        rect = r["rect"]
                        cur.execute("""
                            INSERT INTO ocr_auto_boxes
                                   (tenant_id, job_id, field_name, value, x, y, w, h,
                                    page_number, confidence, method, location, document_type)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s)
                            ON CONFLICT (job_id, field_name, page_number) DO UPDATE
                               SET value = EXCLUDED.value, x = EXCLUDED.x, y = EXCLUDED.y,
                                   w = EXCLUDED.w, h = EXCLUDED.h,
                                   confidence = EXCLUDED.confidence, method = EXCLUDED.method,
                                   location = EXCLUDED.location,
                                   document_type = EXCLUDED.document_type
                        """, (tenant_id, job_id, field, r["value"], rect["x"], rect["y"],
                              rect["w"], rect["h"], r["confidence"], r["method"],
                              location, doc_type))
                        boxes += 1
            except Exception as exc:
                errors += 1
                logger.warning("scan: %s failed: %s", job_id, exc)

            processed += 1
            if processed % 10 == 0:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ocr_scan_runs
                           SET processed = %s, boxes_written = %s, errors = %s, last_job_id = %s
                         WHERE id = %s
                    """, (processed, boxes, errors, job_id, run_id))
                conn.commit()

        # Always checkpoint the chunk before deciding what happens next.
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE ocr_scan_runs
                   SET processed = %s, boxes_written = %s, errors = %s,
                       last_job_id = COALESCE(%s, last_job_id)
                 WHERE id = %s
            """, (processed, boxes, errors, docs[-1][0] if docs else None, run_id))
        conn.commit()

        if remaining_after_chunk:
            logger.info("scan %s chunk done: %s processed, %s remaining",
                        run_id, processed, remaining_after_chunk)
            celery_app.send_task("tasks.scan_auto_boxes", args=[run_id])
            return {"run_id": run_id, "status": "running", "processed": processed,
                    "boxes_written": boxes, "errors": errors,
                    "remaining": remaining_after_chunk}

        with conn.cursor() as cur:
            cur.execute("""
                UPDATE ocr_scan_runs
                   SET status = 'done', finished_at = now()
                 WHERE id = %s AND status <> 'cancelled'
            """, (run_id,))
        conn.commit()
        logger.info("scan %s done: %s docs, %s boxes, %s errors", run_id, processed, boxes, errors)
        return {"run_id": run_id, "status": "done", "processed": processed,
                "boxes_written": boxes, "errors": errors}

    except Exception as exc:
        logger.error("scan %s failed: %s", run_id, exc)
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE ocr_scan_runs SET status = 'failed', error = %s, processed = %s,
                           boxes_written = %s, errors = %s, finished_at = now()
                     WHERE id = %s
                """, (str(exc)[:2000], processed, boxes, errors, run_id))
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def get_document_id(supabase, job_id: str) -> str:
    """Get document UUID by job_id."""
    result = supabase.table("ocr_documents").select("id").eq("job_id", job_id).execute()
    if result.data:
        return result.data[0]["id"]
    raise ValueError(f"Document not found for job_id: {job_id}")


def call_webhook(webhook_url: str, result: dict) -> None:
    """Call webhook with result."""
    import httpx
    try:
        httpx.post(webhook_url, json=result, timeout=10)
    except Exception as e:
        logger.warning(f"Webhook call failed: {e}")


def init_customer_clients():
    """Initialize customer clients from config file.

    Tries multiple paths for the customers.json config file,
    then delegates to the shared factory method.
    """
    from shared.supabase_client import SupabaseClientFactory
    from pathlib import Path

    # Try multiple paths for the config file
    config_paths = [
        Path(__file__).parent.parent / "shared" / "customers.json",
        Path("/app/shared/customers.json"),
        Path("/app/worker/customers.json"),
    ]

    for config_path in config_paths:
        if config_path.exists():
            SupabaseClientFactory.load_customers_from_file(str(config_path))
            return

    raise FileNotFoundError("Could not find customers.json config file")
