"""Tie a scanned document to the container it is about.

ocr_documents.container_number holds the link (migration 021). It is set automatically when
the scan names exactly one container the TMS knows, and by a reviewer from the review page.
A reviewer's choice, including unlinking, is recorded in container_linked_by and never
overridden by a later automatic pass.

Where a number comes from matters. A filename like "TRLU6708252 POD.pdf" was typed by a
person, so a container it names wins over one read off the page. A number read off the page
only counts once it passes the ISO 6346 check digit: a misread almost always fails it.
"""
import logging
import re
from typing import Optional

# fastapi is only imported inside register_container_link_routes: the worker imports this
# module for link_auto, and the worker image has no fastapi.
logger = logging.getLogger(__name__)

_NUMBER_IN_NAME = re.compile(r"[A-Z]{4}\s?\d{7}")


def _clean(value: str) -> str:
    return re.sub(r"[\s-]", "", (value or "").upper())


def candidates(conn, job_id: str) -> tuple[dict, list]:
    """The document's link state, and every valid container number it names.

    Returns (doc, candidates); each candidate says where it was found and whether the TMS
    knows it, with the container's company and status when it does.
    """
    from shared.ocr_engines import iso6346_ok

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, tenant_id, filename, container_number, container_linked_by
              FROM ocr_documents WHERE job_id = %s
            """,
            (job_id,),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError(job_id)
        doc = {"id": row[0], "tenant_id": row[1], "filename": row[2],
               "container_number": row[3], "linked_by": row[4]}
        cur.execute(
            """
            SELECT field_value FROM ocr_extracted_fields
             WHERE document_id = %s AND field_name = 'container_number'
            """,
            (doc["id"],),
        )
        from_fields = [_clean(r[0]) for r in cur.fetchall()]

    found: dict[str, list] = {}
    for n in _NUMBER_IN_NAME.findall((doc["filename"] or "").upper()):
        found.setdefault(_clean(n), []).append("filename")
    for n in from_fields:
        found.setdefault(n, []).append("page")
    found = {n: sorted(set(s)) for n, s in found.items() if iso6346_ok(n)}

    known = {}
    if found:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT upper(trim(container_number)), "Company", "Status", "Terminal"
                  FROM containers
                 WHERE tenant_id = %s AND upper(trim(container_number)) = ANY(%s)
                """,
                (doc["tenant_id"], list(found)),
            )
            known = {r[0]: {"company": r[1], "status": r[2], "terminal": r[3]}
                     for r in cur.fetchall()}

    return doc, [{"container_number": n, "sources": s, "in_tms": n in known, **known.get(n, {})}
                 for n, s in found.items()]


def link_auto(conn, job_id: str) -> Optional[str]:
    """Link the document if it names exactly one TMS container. Returns the link, if any.

    Leaves an existing link, and anything a reviewer decided, alone. Never raises: a
    linking problem must not fail an OCR job.
    """
    try:
        doc, cands = candidates(conn, job_id)
        if doc["container_number"] or doc["linked_by"] == "reviewer":
            return doc["container_number"]
        in_tms = [c for c in cands if c["in_tms"]]
        named = [c for c in in_tms if "filename" in c["sources"]]
        pick = named if len(named) == 1 else in_tms
        if len(pick) != 1:
            return None
        number = pick[0]["container_number"]
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ocr_documents SET container_number = %s, container_linked_by = 'auto'
                 WHERE id = %s AND container_number IS NULL
                   AND container_linked_by IS DISTINCT FROM 'reviewer'
                """,
                (number, doc["id"]),
            )
        conn.commit()
        return number
    except Exception as exc:
        conn.rollback()
        logger.warning("container link skipped for %s: %s", job_id, exc)
        return None


def register_container_link_routes(app, get_current_customer):
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel

    from shared.zone_ocr import get_conn

    class ContainerLinkRequest(BaseModel):
        # None unlinks.
        container_number: Optional[str] = None

    @app.get("/api/v1/documents/{job_id}/container")
    def get_container_link(job_id: str, customer_id: str = Depends(get_current_customer)):
        """The document's container link, and the containers it could be linked to."""
        conn = get_conn()
        try:
            doc, cands = candidates(conn, job_id)
            linked = None
            if doc["container_number"]:
                linked = next((c for c in cands if c["container_number"] == doc["container_number"]),
                              None)
                if linked is None:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT "Company", "Status", "Terminal" FROM containers '
                            "WHERE tenant_id = %s AND upper(trim(container_number)) = %s",
                            (doc["tenant_id"], doc["container_number"]))
                        r = cur.fetchone()
                    linked = {"container_number": doc["container_number"], "in_tms": bool(r),
                              **({"company": r[0], "status": r[1], "terminal": r[2]} if r else {})}
        except LookupError:
            raise HTTPException(status_code=404, detail="document not found")
        finally:
            conn.close()
        return {"linked": linked, "linked_by": doc["linked_by"], "candidates": cands}

    @app.put("/api/v1/documents/{job_id}/container")
    def set_container_link(job_id: str, request: ContainerLinkRequest,
                           customer_id: str = Depends(get_current_customer)):
        """A reviewer links the document to a TMS container, or unlinks it."""
        number = _clean(request.container_number) if request.container_number else None
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT tenant_id FROM ocr_documents WHERE job_id = %s", (job_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="document not found")
                if number:
                    cur.execute(
                        "SELECT 1 FROM containers WHERE tenant_id = %s "
                        "AND upper(trim(container_number)) = %s",
                        (row[0], number))
                    if not cur.fetchone():
                        raise HTTPException(status_code=404,
                                            detail=f"{number} is not a container in the TMS")
                cur.execute(
                    """
                    UPDATE ocr_documents SET container_number = %s, container_linked_by = 'reviewer'
                     WHERE job_id = %s
                    """,
                    (number, job_id),
                )
            conn.commit()
        finally:
            conn.close()
        return {"job_id": job_id, "container_number": number, "linked_by": "reviewer"}
