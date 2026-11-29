"""YTI (Yusen Terminals) gate tickets from Lynx (lynx.yti.com), for tms-eir.

Lynx needs our company's sign-in (saved on the TMS Terminal Logins page, site "yti", encrypted with
TERMINAL_LOGINS_KEY). Gate > Gate Transactions searches through the page's own request
(VITTerminalAccess/GatePreadvise.aspx, Action=Search) and gets JSON rows: transaction no., date,
type (N4 codes: DI pickup import, DM pickup empty, DE pickup export, RM drop empty, RI drop import,
RE drop export, RC/DC chassis), status, truck company, line, container, and a details cell listing
the documents ("CTR EIR", "CTR PKUP", ...) with their gkey/seq. Action=Print with those returns the
document as HTML; the CTR EIR is the gate ticket.

Searching by container without dates returns all of its transactions Lynx still has (its date
filter did not find a known move, so dates are not used). Only our trucking company's moves are
kept: the row names the company ("LAND AIR SEA ..."), the ticket has its code (LLOV).
"""
from __future__ import annotations

import datetime as dt
import html as htmllib
import json
import os
import re

LYNX = "https://lynx.yti.com/"
LOCATION = "YTI"
NAMES = re.compile(r"^\s*(YTI|YUSEN)\b", re.I)          # TERMINAL / Return Location on the broker sheet

# N4 transaction types -> our moves (as for APM tickets)
MOVES = {"DI": "load_out", "DE": "load_out", "DM": "empty_out",
         "RM": "empty_in", "RI": "load_in", "RE": "load_in"}
TYPE_LABEL = {"DI": "Pickup Import", "DE": "Pickup Export", "DM": "Pickup Empty", "DC": "Pickup Bare Chassis",
              "RM": "Drop Off Empty", "RI": "Drop Off Import", "RE": "Drop Off Export", "RC": "Drop Off Chassis"}


def get_login(conn):
    """(username, password) saved for Lynx, or None."""
    from cryptography.fernet import Fernet
    cur = conn.cursor()
    cur.execute("SELECT username, password_enc FROM terminal_logins WHERE site = 'yti' ORDER BY updated_at DESC LIMIT 1")
    r = cur.fetchone()
    conn.commit()
    if not r:
        return None
    key = os.getenv("TERMINAL_LOGINS_KEY", "").strip()
    if not key:
        raise RuntimeError("TERMINAL_LOGINS_KEY is not set for tms-eir")
    return r[0], Fernet(key.encode()).decrypt(r[1].encode()).decode()


def sign_in(page, login):
    page.goto(LYNX + "Login.aspx", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("#username", timeout=30000)
    page.fill("#username", login[0])
    page.fill("#password", login[1])
    page.click("#login-submit-btn")
    for _ in range(60):
        if "login.aspx" not in page.url.lower() and not page.locator("input[type=password]:visible").count():
            break
        page.wait_for_timeout(500)
    else:
        raise RuntimeError("Lynx sign-in did not complete (check the YTI login on the Terminal Logins page)")
    page.goto(LYNX + "Pages/Gate/gate-transactions.aspx", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_function("() => window.jQuery && window.baseURL !== undefined", timeout=30000)


def _text(s) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", str(s or "")))).strip()


def search(page, container: str) -> list[dict]:
    """All of a container's gate transactions Lynx has: [{trans, date, type, status, trucker, line, docs}]."""
    data = page.evaluate("""cn => $.ajax({url: baseURL + "VITTerminalAccess/GatePreadvise.aspx", cache: false, type: "POST",
        data: {Action: "Search", TransNumber: "", TransType: "", TransStatus: "", TransFromDate: "", TransToDate: "",
               Equipment: cn, BookNumber: "", LineID: "", TruckNumber: "", TruckCompany: "", GateApptNo: ""}})""", container)
    if isinstance(data, str) and data.lstrip().lower().startswith("error"):
        if "no gate transactions found" in data.lower():
            return []
        raise RuntimeError("Lynx: " + _text(data)[:200])
    rows = (json.loads(data) if isinstance(data, str) else data).get("aaData") or []
    out = []
    for r in rows:
        cells = [_text(c) for c in r]
        docs = re.findall(r"<td>([^<]*)</td><td>([^<]*)</td><td>([^<]*)</td><td><button[^>]*data-gkey=.([0-9]+).[^>]*data-seq=.([0-9]+).",
                          str(r[-1]))
        out.append({"trans": cells[1], "date": cells[2], "type": cells[3].upper(), "status": cells[4].upper(),
                    "truck_id": cells[6], "trucker": cells[7], "line": cells[9], "equipment": cells[10].upper(),
                    "docs": [{"type": d[0].strip(), "created": d[1].strip(), "gkey": d[3], "seq": d[4]} for d in docs]})
    return out


def ticket_html(page, row: dict, doc: dict) -> str:
    return page.evaluate("""a => $.ajax({url: baseURL + "VITTerminalAccess/GatePreadvise.aspx", cache: false, dataType: "text",
        data: {Action: "Print", gkey: a.gkey, docSeq: a.seq, transNbr: a.trans}})""",
                         {"gkey": doc["gkey"], "seq": doc["seq"], "trans": row["trans"]})


def _when(s):
    s = (s or "").strip()
    for fmt in ("%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return dt.datetime.strptime(s.title(), fmt)
        except ValueError:
            pass
    return None


def parse_ticket(html: str, row: dict) -> dict:
    """Fields of a Lynx CTR EIR replica, in eir_tickets' shape."""
    pairs = []          # (LABEL, value) in page order; SIZE/TYPE appears twice (container, then chassis)
    for m in re.finditer(r"<b>\s*([^<:]+?)\s*:+\s*</b>\s*([^<]*)", html):
        pairs.append((m.group(1).strip().upper(), htmllib.unescape(m.group(2)).strip()))
    f = {}
    sizes = []
    for k, v in pairs:
        if k == "SIZE/TYPE":
            sizes.append(v)
        else:
            f.setdefault(k, v)
    head = re.search(r"class='left'>(.*?)</div>", html, re.S)
    head_lines = [x.strip() for x in re.split(r"<br\s*/?>", head.group(1)) if x.strip()] if head else []
    line = head_lines[-1] if len(head_lines) > 1 else ""
    no = re.search(r"CTR EIR:\s*(\d+)", html)
    cs = (sizes[0] if sizes else "").split()
    move_raw = row["type"]
    return {
        "ticket_no": no.group(1) if no else row["trans"],
        "move_raw": f"{move_raw} {TYPE_LABEL.get(move_raw, '')}".strip(),
        "move": MOVES.get(move_raw, "other"),
        "container": (f.get("CONTAINER") or row["equipment"]).upper(),
        "size": cs[0] if len(cs) > 0 else None,
        "type": cs[1] if len(cs) > 1 else None,
        "height": cs[2] if len(cs) > 2 else None,
        "chassis": f.get("CHASSIS") or None,
        "chassis_size_type": sizes[1] if len(sizes) > 1 else None,
        "line_code": (line.split(":")[0].strip() or row["line"]) if line else row["line"],
        "line_name": line.split(":", 1)[1].strip() if ":" in line else None,
        "trucker_code": (f.get("TRUCK CO.") or "").upper() or None,
        "trucker_name": row["trucker"],
        "arrived_at": _when(f.get("CREATED")),
        "departed_at": _when(f.get("EIRDATE")),
        "vessel": f.get("VESSEL") or None,
        "voyage": None,
        "vessel_call": None,
        "port": f.get("PORT") or None,
        "release_no": f.get("RELEASE") or None,
        "genset": f.get("GENERATOR") or None,
        "driver_id": None,
        "driver_name": f.get("DRIVER NAME") or None,
        "temp": f.get("TEMP") or None,
        "scale_wt": f.get("SCALE WT") or f.get("GROSS WT") or None,
        "seals": f.get("SEALS") or None,
        "interchange_no": row["trans"],
        "fields": dict(f, **{"SIZE/TYPE": sizes, "TRUCK ID": row["truck_id"], "LYNX STATUS": row["status"],
                              "LYNX DOCS": [d["type"] for d in row["docs"]]}),
    }


MOVE_WORDS = {"load_out": "LOAD OUT - full container leaving YTI", "empty_out": "EMPTY OUT - empty container leaving YTI",
              "load_in": "LOAD IN - full container returned to YTI", "empty_in": "EMPTY IN - empty container returned to YTI",
              "other": "CHASSIS / OTHER move"}


DOC_LABEL = {"CTR EIR": "Interchange receipt (CTR EIR) - printed when the truck left the gate",
             "CTR PKUP": "Pickup slip (CTR PKUP) - printed when the truck arrived at the gate"}


def doc_label(doc_type: str) -> str:
    t = (doc_type or "").strip().upper()
    return DOC_LABEL.get(t, t or "Document")


def banner(data: dict, doc_type: str = "CTR EIR") -> str:
    """A strip above the replica saying what the move is in plain words: Lynx prints only the N4
    code (DI, RM, ...). Marked as added by TMS so it isn't mistaken for the terminal's text."""
    import html as h
    move = MOVE_WORDS.get(data.get("move"), data.get("move") or "")
    t = lambda d: d.strftime("%m/%d/%Y %H:%M") if d else ""
    gate = f"{t(data.get('arrived_at'))} - {t(data.get('departed_at'))[-5:]}" if data.get("departed_at") else t(data.get("arrived_at"))
    return ("<div style=\"font:600 15px 'Segoe UI',Arial,sans-serif;background:#16213a;color:#fff;padding:10px 14px;margin:0 0 10px;"
            "border-radius:6px\"><div style=\"font-size:11px;letter-spacing:.08em;opacity:.7\">ADDED BY LASIE TMS - NOT PART OF THE YTI TICKET</div>"
            f"<div style=\"font-size:20px;margin-top:2px\">{h.escape(move)}</div>"
            f"<div style=\"font-weight:600;margin-top:2px\">{h.escape(doc_label(doc_type))}</div>"
            f"<div style=\"font-weight:400;opacity:.9\">{h.escape(data.get('move_raw') or '')} · container {h.escape(data.get('container') or '')}"
            f" · gate {h.escape(gate)} · YTI ticket {h.escape(data.get('ticket_no') or '')}</div></div>")


def render(ctx, html: str, png: str, pdf: str, data: dict | None = None, doc_type: str = "CTR EIR"):
    """PNG + PDF of the replica, styled with Lynx's own stylesheet, with the TMS move banner on top."""
    p = ctx.new_page()
    try:
        page = html.replace("href='/assets/", f"href='{LYNX}assets/")
        if data:
            b = banner(data, doc_type)
            page = page.replace("<body>", "<body>" + b, 1) if "<body>" in page else b + page
        p.set_content(page, wait_until="load", timeout=30000)
        p.screenshot(path=png, full_page=True)
        p.pdf(path=pdf, format="Letter", print_background=True)
    finally:
        p.close()


def save_other_docs(page, ctx, row: dict, data: dict, docs_dir, rel: str, base: str) -> list[dict]:
    """Every other document Lynx keeps for the move (e.g. CTR PKUP), saved next to the main ticket
    as HTML + PNG + PDF with the TMS strip. Returns the extra_docs entries."""
    out = []
    for d in row["docs"]:
        if "EIR" in d["type"].upper():
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", d["type"].lower()).strip("-") or "doc"
        html = ticket_html(page, row, d)
        if not html.strip():
            continue
        (docs_dir / rel / f"{base}_{slug}.html").write_text(html)
        render(ctx, html, str(docs_dir / rel / f"{base}_{slug}.png"), str(docs_dir / rel / f"{base}_{slug}.pdf"), data, d["type"])
        out.append({"type": d["type"], "label": doc_label(d["type"]), "created": d["created"],
                    "html": f"{rel}/{base}_{slug}.html", "png": f"{rel}/{base}_{slug}.png", "pdf": f"{rel}/{base}_{slug}.pdf"})
    return out
