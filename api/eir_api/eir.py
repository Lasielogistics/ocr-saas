"""EIRs (equipment interchange receipts / gate tickets) saved by the tms-eir service.

Read endpoints for the EIR page (ui/eir.html), container details on dispatch, and invoices;
POST /eir/fetch queues a lookup and wakes the service (Postgres NOTIFY eir).
Requires migration 026_eir.sql.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from dispatch_api.helpers import audit
from shared.auth import get_db
from suggestions_api.suggestions import get_user

router = APIRouter(tags=["eir"])

DOCS = Path(os.getenv("DISPATCH_DOCS_DIR", "/data/dispatch-docs"))
CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{6,7}$")
MOVE_LABEL = {"load_out": "Load out", "empty_in": "Empty in", "load_in": "Load in", "empty_out": "Empty out", "other": "Other"}

COLS = ("id, terminal, location, ticket_no, move_raw, move, container, size, type, height, chassis, "
        "chassis_size_type, line_code, line_name, trucker_code, trucker_name, arrived_at, departed_at, vessel, "
        "voyage, vessel_call, port, release_no, genset, driver_id, driver_name, temp, scale_wt, seals, "
        "pdf_path, png_path, fetched_at, extra_docs")


def _row(r) -> dict:
    keys = [c.strip() for c in COLS.split(",")]
    d = dict(zip(keys, r))
    for k in ("arrived_at", "departed_at", "fetched_at"):
        d[k] = d[k].isoformat() if d[k] else None
    d["move_label"] = MOVE_LABEL.get(d["move"], d["move_raw"] or "")
    d["size_type"] = " ".join(x for x in (d["size"], d["type"], d["height"]) if x)
    d["vessel_voyage"] = " ".join(x for x in (d["vessel"], d["voyage"]) if x)
    d["has_pdf"] = bool(d.pop("pdf_path"))
    d["has_png"] = bool(d.pop("png_path"))
    # other documents for the same gate move (YTI: CTR PKUP pickup slip): index + label only
    d["docs"] = [{"i": i, "type": x.get("type"), "label": x.get("label")} for i, x in enumerate(d.pop("extra_docs") or [])]
    return d


def tickets_for(cur, tenant_id, containers: list[str]) -> list[dict]:
    """Saved EIRs for some containers, oldest first (used by invoices and dispatch)."""
    if not containers:
        return []
    cur.execute(f"SELECT {COLS} FROM eir_tickets WHERE tenant_id = %s AND container = ANY(%s) ORDER BY arrived_at",
                (tenant_id, [c.strip().upper() for c in containers]))
    return [_row(r) for r in cur.fetchall()]


def eir_pdf_paths(cur, tenant_id, containers: list[str]) -> list[Path]:
    """PDF files of a container's EIRs, oldest first (attached to invoices)."""
    if not containers:
        return []
    cur.execute("""SELECT pdf_path FROM eir_tickets WHERE tenant_id = %s AND container = ANY(%s)
                    AND pdf_path IS NOT NULL ORDER BY arrived_at""",
                (tenant_id, [c.strip().upper() for c in containers]))
    return [DOCS / r[0] for r in cur.fetchall() if (DOCS / r[0]).is_file()]


@router.get("/eir/tickets")
def list_tickets(container: Optional[str] = None, move: Optional[str] = None,
                 date_from: Optional[str] = None, date_to: Optional[str] = None,
                 user: dict = Depends(get_user)):
    where, args = ["tenant_id = %s"], [user["tenant_id"]]
    if container:
        where.append("container ILIKE %s"); args.append(f"%{container.strip().upper()}%")
    if move:
        where.append("move = %s"); args.append(move)
    if date_from:
        where.append("arrived_at >= %s"); args.append(date_from)
    if date_to:
        where.append("arrived_at < %s::date + 1"); args.append(date_to)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT {COLS} FROM eir_tickets WHERE {' AND '.join(where)} ORDER BY arrived_at DESC NULLS LAST LIMIT 1000", args)
        return {"tickets": [_row(r) for r in cur.fetchall()]}
    finally:
        conn.close()


@router.get("/eir/container/{container}")
def for_container(container: str, user: dict = Depends(get_user)):
    c = container.strip().upper()
    conn = get_db()
    try:
        cur = conn.cursor()
        tickets = tickets_for(cur, user["tenant_id"], [c])
        cur.execute("""SELECT id, kind, event_date, source, status, attempts, last_error, created_at, done_at
                         FROM eir_requests WHERE tenant_id = %s AND container = %s ORDER BY id DESC LIMIT 20""",
                    (user["tenant_id"], c))
        reqs = [_req(r) for r in cur.fetchall()]
        return {"container": c, "tickets": tickets, "requests": reqs}
    finally:
        conn.close()


class SummaryIn(BaseModel):
    containers: list[str]


@router.post("/eir/summary")
def summary(body: SummaryIn, user: dict = Depends(get_user)):
    """EIRs and waiting lookups for many containers at once (Broker Sheet page)."""
    cs = sorted({re.sub(r"\s+", "", c or "").upper() for c in body.containers[:2000]} - {""})
    # pending = lookups someone is waiting on; watching = the nightly "anything at APM today?" check
    # for containers still out, which is background work and shouldn't show as fetching.
    out = {c: {"tickets": [], "pending": 0, "watching": 0} for c in cs}
    if not cs:
        return {"containers": out}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, container, move, move_raw, ticket_no, arrived_at, departed_at, terminal
                         FROM eir_tickets WHERE tenant_id = %s AND container = ANY(%s) ORDER BY arrived_at""",
                    (user["tenant_id"], cs))
        for r in cur.fetchall():
            out[r[1]]["tickets"].append({
                "id": r[0], "move": r[2], "move_label": MOVE_LABEL.get(r[2], r[3] or ""), "ticket_no": r[4],
                "arrived_at": r[5].isoformat() if r[5] else None, "departed_at": r[6].isoformat() if r[6] else None,
                "terminal": r[7]})
        cur.execute("""SELECT container, count(*) FILTER (WHERE source <> 'sweep'), count(*) FILTER (WHERE source = 'sweep')
                         FROM eir_requests WHERE tenant_id = %s AND container = ANY(%s)
                         AND status = 'pending' GROUP BY 1""", (user["tenant_id"], cs))
        for c, n, w in cur.fetchall():
            out[c]["pending"] = n
            out[c]["watching"] = w
        return {"containers": out}
    finally:
        conn.close()


def _req(r) -> dict:
    return {"id": r[0], "kind": r[1], "event_date": r[2].isoformat(), "source": r[3], "status": r[4],
            "attempts": r[5], "message": r[6], "created_at": r[7].isoformat() if r[7] else None,
            "done_at": r[8].isoformat() if r[8] else None}


@router.get("/eir/requests")
def recent_requests(limit: int = 50, user: dict = Depends(get_user)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, kind, event_date, source, status, attempts, last_error, created_at, done_at, container, terminal
                         FROM eir_requests WHERE tenant_id = %s ORDER BY (status = 'pending') DESC, id DESC LIMIT %s""",
                    (user["tenant_id"], min(limit, 200)))
        out = []
        for r in cur.fetchall():
            d = _req(r); d["container"] = r[9]; d["terminal"] = r[10]; out.append(d)
        cur.execute("SELECT count(*) FROM eir_requests WHERE tenant_id = %s AND status = 'pending'", (user["tenant_id"],))
        return {"requests": out, "pending": cur.fetchone()[0]}
    finally:
        conn.close()


class FetchIn(BaseModel):
    container: str
    date: str                       # YYYY-MM-DD: roughly when the truck was at the terminal
    kind: str = "around"            # around | out | in
    terminal: str = "APM"           # APM | YTI (where the gate move was)


@router.post("/eir/fetch")
def fetch(body: FetchIn, user: dict = Depends(get_user)):
    c = re.sub(r"\s+", "", body.container).upper()
    if not CONTAINER_RE.match(c):
        raise HTTPException(status_code=422, detail="That doesn't look like a container number (4 letters + 7 digits)")
    try:
        d = dt.date.fromisoformat(body.date)
    except ValueError:
        raise HTTPException(status_code=422, detail="Give a date")
    if body.kind not in ("around", "out", "in"):
        raise HTTPException(status_code=422, detail="kind must be around, out or in")
    terminal = (body.terminal or "APM").strip().upper()
    if terminal not in ("APM", "YTI"):
        raise HTTPException(status_code=422, detail="EIR lookup works for APM and YTI only so far")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO eir_requests (tenant_id, terminal, container, kind, event_date, source, source_note, requested_by)
                       VALUES (%s, %s, %s, %s, %s, 'manual', 'asked for in TMS', %s)
                       ON CONFLICT (tenant_id, terminal, container, kind, event_date) DO UPDATE
                          SET status = 'pending', next_try_at = now(), attempts = 0, last_error = NULL, done_at = NULL,
                              source = 'manual', requested_by = EXCLUDED.requested_by
                       RETURNING id""", (user["tenant_id"], terminal, c, body.kind, d, user["sub"]))
        rid = cur.fetchone()[0]
        cur.execute("SELECT pg_notify('eir', %s)", (str(rid),))
        audit(conn, user["tenant_id"], user["sub"], "eir_fetch", "eir_requests", None,
              {"request_id": rid, "container": c, "date": d.isoformat(), "terminal": terminal})
        conn.commit()
        return {"ok": True, "request_id": rid}
    finally:
        conn.close()


@router.get("/eir/tickets/{ticket_id}/doc/{i}/{kind}")
def ticket_doc_file(ticket_id: int, i: int, kind: str, user: dict = Depends(get_user)):
    """Another document of the same gate move (e.g. YTI's CTR PKUP pickup slip)."""
    if kind not in ("pdf", "png"):
        raise HTTPException(status_code=404, detail="Unknown file")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT extra_docs, container, ticket_no, move, arrived_at FROM eir_tickets WHERE id = %s AND tenant_id = %s",
                    (ticket_id, user["tenant_id"]))
        r = cur.fetchone()
    finally:
        conn.close()
    docs = (r[0] if r else None) or []
    if not (0 <= i < len(docs)) or not docs[i].get(kind) or not (DOCS / docs[i][kind]).is_file():
        raise HTTPException(status_code=404, detail="File not found")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", docs[i].get("type") or "doc").strip("-")
    name = f"{slug}_{r[1]}_{r[3]}_{r[4].strftime('%Y-%m-%d') if r[4] else ''}_{r[2]}.{kind}"
    return FileResponse(DOCS / docs[i][kind], media_type="application/pdf" if kind == "pdf" else "image/png",
                        filename=name, content_disposition_type="inline")


@router.get("/eir/tickets/{ticket_id}/file/{kind}")
def ticket_file(ticket_id: int, kind: str, user: dict = Depends(get_user)):
    if kind not in ("pdf", "png"):
        raise HTTPException(status_code=404, detail="Unknown file")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT {kind}_path, container, ticket_no, move, arrived_at FROM eir_tickets WHERE id = %s AND tenant_id = %s",
                    (ticket_id, user["tenant_id"]))
        r = cur.fetchone()
    finally:
        conn.close()
    if not r or not r[0] or not (DOCS / r[0]).is_file():
        raise HTTPException(status_code=404, detail="File not found")
    name = f"EIR_{r[1]}_{r[3]}_{r[4].strftime('%Y-%m-%d') if r[4] else ''}_{r[2]}.{kind}"
    return FileResponse(DOCS / r[0], media_type="application/pdf" if kind == "pdf" else "image/png",
                        filename=name, content_disposition_type="inline")
