"""Container tracking from the steamship lines, captured by the TMS Tracker Chrome extension.

Flow: Broker Sheet "Track" link -> the line's tracking page opens in the user's own Chrome -> the
extension (browser-extension/) forwards the data that page received to POST /tracking/capture ->
stored raw in carrier_captures, read by tracking_api.parsers into container_tracking -> shown on
the Broker Sheet via POST /tracking/summary. The server never calls the carriers' sites.

GET /tracking/rules tells the extension what to forward per line. Lines with a reader send only
the known data response; lines without one ("learning") send any JSON response and the page text
that mention the container, so a reader can be written from real captures and run over them
later with POST /tracking/reparse.

Requires migration 029_container_tracking.sql.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from shared.auth import get_db
from suggestions_api.suggestions import get_user
from tracking_api.parsers import CONTAINER_RE, PARSERS

router = APIRouter(tags=["tracking"])

MAX_BODY = 3_000_000

# hosts: where the extension listens (must also be in the extension's manifest host_permissions).
# json_url: regex of the data request to forward; None = learning mode (any JSON naming the box).
# page: send the page once it shows the container (True/"text" = visible text, "html" = the HTML).
# fill: for sites that can't take the number in the address, the form to fill (extension >= 1.1).
LINES = {
    "MAEU": {"name": "Maersk", "hosts": ["www.maersk.com"],
             "json_url": r"^https://api\.maersk\.com/synergy/tracking/[A-Za-z0-9]+", "page": False},
    "ONEY": {"name": "ONE", "hosts": ["ecomm.one-line.com", "www.one-line.com"],
             "json_url": r"^https://ecomm\.one-line\.com/api/v\d+/edh/containers/track-and-trace/", "page": False},
    # ShipmentLink can't be opened with the number in the address: the extension picks "Container
    # No.", types the number and presses Submit once per Track click (a captcha, if shown, is the
    # user's). Results are built into the page, so the page's HTML is what gets sent.
    "EGLV": {"name": "Evergreen", "hosts": ["ct.shipmentlink.com", "www.shipmentlink.com"], "json_url": None, "page": "html",
             "fill": {"url": r"/servlet/TDB1_CargoTracking\.do", "check": "#nav-quick #s_cntr", "input": "#nav-quick #NO",
                      "submit": "#nav-quick input[type=button][value=Submit]"}},
    "MSCU": {"name": "MSC", "hosts": ["www.msc.com"], "json_url": None, "page": True},
    "HDMU": {"name": "HMM", "hosts": ["www.hmm21.com"], "json_url": None, "page": True},
    "HLCU": {"name": "Hapag-Lloyd", "hosts": ["www.hapag-lloyd.com"], "json_url": None, "page": True},
    "COSU": {"name": "COSCO", "hosts": ["elines.coscoshipping.com"], "json_url": None, "page": True},
    "ZIMU": {"name": "ZIM", "hosts": ["www.zim.com"], "json_url": None, "page": True},
    "WHLC": {"name": "Wan Hai", "hosts": ["www.wanhai.com"], "json_url": None, "page": True},
    "CMDU": {"name": "CMA CGM", "hosts": ["www.cma-cgm.com"], "json_url": None, "page": True},
}

ROW_COLS = ("carrier", "status", "vessel", "voyage", "pol", "pod_terminal", "pod_locode", "terminal", "atd", "eta",
            "eta_original", "eta_previous", "ata", "discharged_at", "original_vessel", "carrier_updated_at")


@router.get("/tracking/rules")
def rules(user: dict = Depends(get_user)):
    """What the extension forwards on each line's site (TMS-side so it changes without a reinstall)."""
    return {"version": 1, "lines": [
        {"scac": k, "name": v["name"], "hosts": v["hosts"], "json_url": v["json_url"], "page": v["page"],
         "fill": v.get("fill"), "reader": k in PARSERS} for k, v in LINES.items()]}


class CaptureIn(BaseModel):
    carrier: str
    kind: str                       # 'json' | 'page'
    body: str
    container: Optional[str] = None
    source_url: Optional[str] = None
    page_url: Optional[str] = None


def _store_rows(cur, tenant_id, capture_id: int, rows: list[dict]):
    for r in rows:
        vals = [r.get(c) for c in ROW_COLS]
        cur.execute(f"""
            INSERT INTO container_tracking (tenant_id, container, {", ".join(ROW_COLS)}, checked_at, capture_id)
            VALUES (%s, %s, {", ".join(["%s"] * len(ROW_COLS))}, now(), %s)
            ON CONFLICT (tenant_id, container) DO UPDATE SET
                {", ".join(f"{c} = EXCLUDED.{c}" for c in ROW_COLS)},
                eta_seen_previous = CASE WHEN container_tracking.eta IS NOT NULL
                                          AND container_tracking.eta IS DISTINCT FROM EXCLUDED.eta
                                         THEN container_tracking.eta ELSE container_tracking.eta_seen_previous END,
                checked_at = now(), capture_id = EXCLUDED.capture_id
            WHERE container_tracking.capture_id IS NULL OR EXCLUDED.capture_id >= container_tracking.capture_id""",
                    [tenant_id, r["container"], *vals, capture_id])


def _parse(cur, tenant_id, capture_id: int, carrier: str, kind: str, body: str) -> tuple[list[dict], Optional[str]]:
    parser = PARSERS.get(carrier)
    if not parser:
        err = f"no reader yet for {LINES.get(carrier, {}).get('name', carrier)}; capture kept for later"
        cur.execute("UPDATE carrier_captures SET parsed_ok = false, parse_error = %s WHERE id = %s", (err, capture_id))
        return [], err
    try:
        rows = parser(body, kind)
    except Exception as e:          # a reader failing must not lose the capture
        err = f"{type(e).__name__}: {str(e)[:300]}"
        cur.execute("UPDATE carrier_captures SET parsed_ok = false, parse_error = %s WHERE id = %s", (err, capture_id))
        return [], err
    _store_rows(cur, tenant_id, capture_id, rows)
    cur.execute("UPDATE carrier_captures SET parsed_ok = true, parse_error = NULL WHERE id = %s", (capture_id,))
    return rows, None


def _out(r: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}


@router.post("/tracking/capture")
def capture(body: CaptureIn, user: dict = Depends(get_user)):
    carrier = body.carrier.strip().upper()
    if carrier not in LINES:
        raise HTTPException(400, "Unknown steamship line")
    if body.kind not in ("json", "page"):
        raise HTTPException(400, "kind must be json or page")
    if not body.body or len(body.body) > MAX_BODY:
        raise HTTPException(413, "Capture is empty or too large")
    cn = re.sub(r"\s+", "", body.container or "").upper() or None
    if cn and not CONTAINER_RE.match(cn):
        cn = None
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO carrier_captures (tenant_id, carrier, container, kind, source_url, page_url, body, captured_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (user["tenant_id"], carrier, cn, body.kind, (body.source_url or "")[:2000] or None,
                     (body.page_url or "")[:2000] or None, body.body, user["sub"]))
        capture_id = cur.fetchone()[0]
        rows, err = _parse(cur, user["tenant_id"], capture_id, carrier, body.kind, body.body)
        conn.commit()
        if err and cn and carrier in PARSERS:
            # A page sends several responses; one the reader doesn't use (kept raw) shouldn't make
            # the extension's note say "saved for later" over the ETA it just showed. Answer with
            # what TMS holds for the container instead.
            cur.execute(f"SELECT {', '.join(ROW_COLS)} FROM container_tracking WHERE tenant_id = %s AND container = %s",
                        (user["tenant_id"], cn))
            held = cur.fetchone()
            if held:
                rows = [dict(zip(ROW_COLS, held), container=cn)]
        return {"ok": err is None, "capture_id": capture_id, "error": err, "containers": [_out(r) for r in rows]}
    finally:
        conn.close()


class SummaryIn(BaseModel):
    containers: list[str]


@router.post("/tracking/summary")
def summary(body: SummaryIn, user: dict = Depends(get_user)):
    """Latest tracking per container (Broker Sheet)."""
    cs = sorted({re.sub(r"\s+", "", c or "").upper() for c in body.containers[:2000]} - {""})
    if not cs:
        return {"containers": {}}
    conn = get_db()
    try:
        cur = conn.cursor()
        cols = ROW_COLS + ("eta_seen_previous", "checked_at")
        cur.execute(f"SELECT container, {', '.join(cols)} FROM container_tracking WHERE tenant_id = %s AND container = ANY(%s)",
                    (user["tenant_id"], cs))
        out = {}
        for r in cur.fetchall():
            d = _out(dict(zip(cols, r[1:])))
            d["line_name"] = LINES.get(d["carrier"], {}).get("name", d["carrier"])
            out[r[0]] = d
        return {"containers": out}
    finally:
        conn.close()


class ReparseIn(BaseModel):
    carrier: str
    only_failed: bool = True


@router.post("/tracking/reparse")
def reparse(body: ReparseIn, user: dict = Depends(get_user)):
    """Run a (new or fixed) reader over stored captures of one line, oldest first."""
    carrier = body.carrier.strip().upper()
    if carrier not in PARSERS:
        raise HTTPException(400, "No reader for that line yet")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"""SELECT id, kind, body FROM carrier_captures WHERE tenant_id = %s AND carrier = %s
                        {"AND parsed_ok IS NOT TRUE" if body.only_failed else ""} ORDER BY id""",
                    (user["tenant_id"], carrier))
        done = failed = 0
        for cid, kind, b in cur.fetchall():
            _, err = _parse(cur, user["tenant_id"], cid, carrier, kind, b)
            failed += bool(err)
            done += not err
        conn.commit()
        return {"read": done, "failed": failed}
    finally:
        conn.close()
