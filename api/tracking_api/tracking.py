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
# fill / fill_bl: for sites that can't take the number in the address, the form to fill for a
# container / B/L search (extension >= 1.1 / 1.2).
# follow_bl: on a results list (url), once it shows the B/L, open href ({b} = B/L number) in the
# same tab (extension >= 1.4).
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
                      "submit": "#nav-quick input[type=button][value=Submit]"},
             "fill_bl": {"url": r"/servlet/TDB1_CargoTracking\.do", "check": "#nav-quick #s_bl", "input": "#nav-quick #NO",
                         "submit": "#nav-quick input[type=button][value=Submit]"}},
    "MSCU": {"name": "MSC", "hosts": ["www.msc.com"], "json_url": None, "page": True},
    # HMM Track & Trace: one box per kind (B/L: name srchBlNo1, 12 chars = MBOL without HDMU; container:
    # #srchCntrNoArea), button "Retrieve". Results are loaded by the page's scripts (learning mode keeps
    # any JSON naming the number) and shown on the page (HTML sent too).
    "HDMU": {"name": "HMM", "hosts": ["www.hmm21.com"], "json_url": None, "page": "html",
             "fill": {"url": r"/trackNTrace/TrackNTrace\.do", "input": "#srchCntrNoArea input[type=text]", "submit_text": "Retrieve"},
             "fill_bl": {"url": r"/trackNTrace/TrackNTrace\.do", "input": "#srchBlNoArea input[name=srchBlNo1]", "submit_text": "Retrieve"}},
    "HLCU": {"name": "Hapag-Lloyd", "hosts": ["www.hapag-lloyd.com"], "json_url": None, "page": True},
    "COSU": {"name": "COSCO", "hosts": ["elines.coscoshipping.com"], "json_url": None, "page": True},
    "ZIMU": {"name": "ZIM", "hosts": ["www.zim.com"], "json_url": None, "page": True},
    # Results come as a page (tracking_data_list.xhtml); send its HTML so the reader can use the tables.
    # The query form (id cargoTrackV2Bean) posts to a new tab; the tracker (>= 1.3) keeps it in the same
    # tab, since Chrome blocks tabs opened by script. Dropdown defaults to "Book No. / BL no.".
    "WHLC": {"name": "Wan Hai", "hosts": ["www.wanhai.com"], "json_url": None, "page": "html",
             "fill": {"url": r"/cargo_track_v2/tracking_query\.xhtml", "form": "#cargoTrackV2Bean", "input": "#q_ref_no1",
                      "select": "#cargoTrackV2Bean select", "select_text": "container", "submit_text": "Query", "same_tab": True},
             "fill_bl": {"url": r"/cargo_track_v2/tracking_query\.xhtml", "form": "#cargoTrackV2Bean", "input": "#q_ref_no1",
                         "select": "#cargoTrackV2Bean select", "select_text": "B/?L", "submit_text": "Query", "same_tab": True},
             # The results list then links "B/L Data" (window.open of this address; the page is empty
             # without a search in the session, so it can't be linked from TMS directly).
             "follow_bl": {"url": r"/cargo_track_v2/tracking_data_list\.xhtml",
                           "href": "/views/cargo_track_v2/tracking_data_page_by_bl_redirect.xhtml?ref_no={b}&ref_type=MFT"}},
    "CMDU": {"name": "CMA CGM", "hosts": ["www.cma-cgm.com"], "json_url": None, "page": True},
}

ROW_COLS = ("carrier", "status", "vessel", "voyage", "pol", "pod_terminal", "pod_locode", "terminal", "atd", "eta",
            "eta_original", "eta_previous", "ata", "discharged_at", "original_vessel", "carrier_updated_at")


@router.get("/tracking/rules")
def rules(user: dict = Depends(get_user)):
    """What the extension forwards on each line's site (TMS-side so it changes without a reinstall)."""
    return {"version": 1, "lines": [
        {"scac": k, "name": v["name"], "hosts": v["hosts"], "json_url": v["json_url"], "page": v["page"],
         "fill": v.get("fill"), "fill_bl": v.get("fill_bl"), "follow_bl": v.get("follow_bl"), "reader": k in PARSERS} for k, v in LINES.items()]}


class CaptureIn(BaseModel):
    carrier: str
    kind: str                       # 'json' | 'page'
    body: str
    container: Optional[str] = None
    bl: Optional[str] = None        # MBOL of the Broker Sheet row the page was opened for (tracker >= 1.2)
    search_by: Optional[str] = None # 'container' | 'bl'
    source_url: Optional[str] = None
    page_url: Optional[str] = None


def norm_bl(v) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())


def bl_number(bl: str) -> str:
    """The part the lines' search boxes want: the MBOL without its 4-letter line prefix."""
    m = re.match(r"^[A-Z]{4}([A-Z0-9]{8,})$", bl)
    return m.group(1) if m else bl


def _store_rows(cur, tenant_id, capture_id: int, rows: list[dict]):
    for r in rows:
        vals = [r.get(c) for c in ROW_COLS]
        cur.execute(f"""
            INSERT INTO container_tracking (tenant_id, container, bl, {", ".join(ROW_COLS)}, checked_at, capture_id)
            VALUES (%s, %s, %s, {", ".join(["%s"] * len(ROW_COLS))}, now(), %s)
            ON CONFLICT (tenant_id, container, bl) DO UPDATE SET
                {", ".join(f"{c} = EXCLUDED.{c}" for c in ROW_COLS)},
                eta_seen_previous = CASE WHEN container_tracking.eta IS NOT NULL
                                          AND container_tracking.eta IS DISTINCT FROM EXCLUDED.eta
                                         THEN container_tracking.eta ELSE container_tracking.eta_seen_previous END,
                checked_at = now(), capture_id = EXCLUDED.capture_id
            WHERE container_tracking.capture_id IS NULL OR EXCLUDED.capture_id >= container_tracking.capture_id""",
                    [tenant_id, r["container"], r.get("bl") or "", *vals, capture_id])


def _parse(cur, tenant_id, capture_id: int, carrier: str, kind: str, body: str,
           bl: Optional[str] = None, search_by: Optional[str] = None, urls: str = "") -> tuple[list[dict], Optional[str]]:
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
    # Which shipment: the line's own answer (reader sets "bl"), else the B/L that was searched, but
    # only if this response is really about it (its number is in the response or the address).
    searched = ""
    if bl and search_by == "bl":
        n = bl_number(bl)
        if n in body.upper() or n in urls.upper():
            searched = bl
    for r in rows:
        r["bl"] = norm_bl(r.get("bl")) or searched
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
    bl = norm_bl(body.bl)[:40] or None
    search_by = body.search_by if body.search_by in ("container", "bl") else ("container" if cn else None)
    urls = (body.source_url or "") + " " + (body.page_url or "")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO carrier_captures (tenant_id, carrier, container, bl, search_by, kind, source_url, page_url, body, captured_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (user["tenant_id"], carrier, cn, bl, search_by, body.kind, (body.source_url or "")[:2000] or None,
                     (body.page_url or "")[:2000] or None, body.body, user["sub"]))
        capture_id = cur.fetchone()[0]
        rows, err = _parse(cur, user["tenant_id"], capture_id, carrier, body.kind, body.body, bl, search_by, urls)
        conn.commit()
        if rows and cn:          # the box asked about first in the extension's note
            rows.sort(key=lambda r: (r["container"] != cn, r.get("bl") != (bl or "")))
        if err and (cn or bl) and carrier in PARSERS:
            # A page sends several responses; one the reader doesn't use (kept raw) shouldn't make
            # the extension's note say "saved for later" over the ETA it just showed. Answer with
            # what TMS holds for that container / B/L instead.
            cur.execute(f"""SELECT container, bl, {', '.join(ROW_COLS)} FROM container_tracking
                            WHERE tenant_id = %s AND (container = %s OR bl = %s)
                            ORDER BY container = %s DESC, bl = %s DESC, checked_at DESC LIMIT 1""",
                        (user["tenant_id"], cn, bl or "-", cn, bl or "-"))
            held = cur.fetchone()
            if held:
                rows = [dict(zip(("container", "bl") + ROW_COLS, held))]
        return {"ok": err is None, "capture_id": capture_id, "error": err, "containers": [_out(r) for r in rows]}
    finally:
        conn.close()


class SummaryIn(BaseModel):
    containers: list[str] = []
    bls: list[str] = []


@router.post("/tracking/summary")
def summary(body: SummaryIn, user: dict = Depends(get_user)):
    """Tracking results for the Broker Sheet's containers and MBOLs: every (container, B/L) result
    that involves one of them. The page matches them to rows (same box + same B/L first)."""
    cs = sorted({re.sub(r"\s+", "", c or "").upper() for c in body.containers[:3000]} - {""})
    bls = sorted({norm_bl(b) for b in body.bls[:3000]} - {""})
    if not cs and not bls:
        return {"rows": []}
    conn = get_db()
    try:
        cur = conn.cursor()
        cols = ("container", "bl") + ROW_COLS + ("eta_seen_previous", "checked_at")
        cur.execute(f"""SELECT {', '.join(cols)} FROM container_tracking
                        WHERE tenant_id = %s AND (container = ANY(%s) OR (bl <> '' AND bl = ANY(%s)))""",
                    (user["tenant_id"], cs, bls))
        out = []
        for r in cur.fetchall():
            d = _out(dict(zip(cols, r)))
            d["line_name"] = LINES.get(d["carrier"], {}).get("name", d["carrier"])
            out.append(d)
        return {"rows": out}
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
        cur.execute(f"""SELECT id, kind, body, bl, search_by, coalesce(source_url, '') || ' ' || coalesce(page_url, '')
                        FROM carrier_captures WHERE tenant_id = %s AND carrier = %s
                        {"AND parsed_ok IS NOT TRUE" if body.only_failed else ""} ORDER BY id""",
                    (user["tenant_id"], carrier))
        done = failed = 0
        for cid, kind, b, bl, search_by, urls in cur.fetchall():
            _, err = _parse(cur, user["tenant_id"], cid, carrier, kind, b, bl, search_by, urls)
            failed += bool(err)
            done += not err
        conn.commit()
        return {"read": done, "failed": failed}
    finally:
        conn.close()
