"""Delivery orders: the DOs and booking confirmations customers send, read for a person to confirm.

Uploaded on delivery_orders.html. Every page goes through Unlimited OCR 2, PDF or photo alike.
It returns a form as HTML tables with each box a cell of its own, so fields come straight off
the cells: a caption cell and the value beside it ("| VESSEL & VOYAGE | CSCL BOHAI SEA 080W |"),
"LABEL : value" inside a cell, or a box captioned on top with the value in the cell under it
("| EMPTY PICK UP | CARGO PICK UP |" over "| PACIFIC CONTAINER TERMINAL ... |  |"). The empty
cell is what says the cargo pick-up box is blank. Every value is a copy of what was read, and
every label/value pair found, mapped or not, is kept in `extracted.pairs` for the review page.

No LLM: Qwen3.5 4B and 9B and gpt-oss-20b were tried on Golden Bridge booking GBI-2607389 and
all of them filled the blank cargo pick-up box from the terminal beside it. A new customer's
layout may need a few labels added to _LABELS; POST .../reread?ocr=false then re-maps an order
from the stored read without running OCR again.

Registered onto ocr_api like zone_routes, so changes here ship with a restart. Reading runs on
one background thread, since a page takes ~30s in Unlimited OCR 2.
"""
import hashlib
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from fastapi import Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, create_model

from shared.ocr_engines import _rapidocr_page, iso6346_ok, unlimited_ocr2_raw
from shared.zone_ocr import DEFAULT_TENANT_ID, get_conn

logger = logging.getLogger(__name__)

STORE_DIR = Path(os.getenv("DELIVERY_ORDER_DIR", "/data/ocr/delivery_orders"))
EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
MAX_BYTES = 50 * 1024 * 1024
MAX_PAGES = 10
RENDER_DPI = 200

# The fields a person confirms, in form order. `containers` is the one list.
TEXT_FIELDS = [
    "order_type",
    "customer", "customer_contact", "customer_email", "customer_phone",
    "booking_number", "bill_of_lading", "house_bill", "reference_number",
    "steamship_line", "vessel_voyage", "shipper", "consignee",
    "commodity", "weight", "hazmat", "equipment",
    "pickup_location", "delivery_location", "return_location",
    "eta", "etd", "last_free_day", "earliest_return_date", "port_cutoff", "doc_cutoff",
    "appointment", "notes",
]
CONTAINER_KEYS = ["container_number", "size_type", "seal_number", "weight"]

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="delivery-order")


# ---------------------------------------------------------------------------- database

def _db(sql: str, params=(), fetch: Optional[str] = None):
    from psycopg2.extras import RealDictCursor

    conn = get_conn()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
    finally:
        conn.close()


def _update(order_id: str, **cols) -> None:
    from psycopg2.extras import Json

    cols = {k: Json(v) if isinstance(v, (dict, list)) else v for k, v in cols.items()}
    sets = ", ".join(f"{k} = %s" for k in cols)
    _db(f"UPDATE delivery_orders SET {sets} WHERE id = %s", (*cols.values(), order_id))


# ---------------------------------------------------------------------------- reading

def _load_pages(path: Path) -> tuple[list, int]:
    """(page images, total page count). Only the first MAX_PAGES are rendered."""
    if path.suffix.lower() == ".pdf":
        from pdf2image import convert_from_path, pdfinfo_from_path

        total = int(pdfinfo_from_path(str(path))["Pages"])
        return convert_from_path(str(path), dpi=RENDER_DPI, last_page=min(total, MAX_PAGES)), total

    from PIL import Image, ImageOps

    pages = []
    with Image.open(path) as im:
        total = getattr(im, "n_frames", 1)
        for i in range(min(total, MAX_PAGES)):
            im.seek(i)
            # A phone photo is stored sideways with an EXIF note saying which way is up.
            pages.append(ImageOps.exif_transpose(im).convert("RGB"))
    return pages, total


def flatten_photo(image):
    """(image, True) with the page cut out of a photo and warped flat, else (image, False).

    Unlimited OCR 2 reads a tilted page as a stack of one-row tables and loses captions in the
    right-hand column: on a hand-held photo of booking GBI-2607389 it dropped the carrier, ETD,
    ETA and early return, and read all four once the page was flattened.

    Only a page lying on something darker counts. A scan's largest outline is the form's own
    border, with more white paper and the letterhead outside it, and cropping to that would
    throw the letterhead away.
    """
    import cv2
    import numpy as np
    from PIL import Image

    rgb = np.asarray(image.convert("RGB"))
    h, w = rgb.shape[:2]
    scale = 1000 / max(h, w)
    small = cv2.resize(rgb, (int(w * scale), int(h * scale)))
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (5, 5), 0)
    edges = cv2.dilate(cv2.Canny(gray, 50, 150), np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    area = gray.shape[0] * gray.shape[1]
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        quad = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        if len(quad) != 4 or not 0.3 * area < cv2.contourArea(quad) < 0.97 * area:
            continue
        mask = np.zeros(gray.shape, np.uint8)
        cv2.fillConvexPoly(mask, quad.reshape(4, 2), 255)
        if gray[mask == 0].mean() > gray[mask > 0].mean() - 30:
            return image, False
        pts = quad.reshape(4, 2).astype("float32") / scale
        s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
        tl, br, tr, bl = pts[s.argmin()], pts[s.argmax()], pts[d.argmin()], pts[d.argmax()]
        width = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
        height = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
        target = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], "float32")
        matrix = cv2.getPerspectiveTransform(np.array([tl, tr, br, bl]), target)
        return Image.fromarray(cv2.warpPerspective(rgb, matrix, (width, height))), True
    return image, False


_BLOCK = re.compile(r"<BLOCK>(\w+)(?:<LEVEL\d+>)?\[([\d,\s]+)\]<FORK>")
_SPECIAL = re.compile(r"</?PAGE>|<｜[^｜]*｜>")


def _cell_lines(fragment: str) -> list:
    import html

    text = html.unescape(re.sub(r"<(?!br\b)[^>]+>", "", fragment, flags=re.I))
    lines = (re.sub(r"\s+", " ", l).strip() for l in re.split(r"<br\s*/?>|\n", text, flags=re.I))
    return [l for l in lines if l]


def uocr_blocks(raw: str) -> list:
    """Unlimited OCR 2's output as [{"kind", "rows"}], a row a list of cells, a cell a list of lines.

    A text block is one row of one cell. Each <table> is a block of its own, laid out as a grid
    (see _table_grid).
    """
    parts = _BLOCK.split(_SPECIAL.sub("", raw))
    blocks = []
    for kind, content in zip(parts[1::3], parts[3::3]):
        if kind == "image":
            continue
        if "<table" not in content:
            lines = _cell_lines(content)
            if lines:
                blocks.append({"kind": kind, "rows": [[lines]]})
            continue
        # Split on </table>, not findall: a read cut off mid-loop leaves the last one open.
        for table in content.split("</table>"):
            rows = _table_grid(table)
            if rows:
                blocks.append({"kind": "table", "rows": rows})
    return blocks


_CELL = re.compile(r"<t[dh]([^>]*)>(.*?)(?=<t[dh][\s>]|$)", re.S | re.I)


def _span(attrs: str, name: str) -> int:
    m = re.search(rf'{name}\s*=\s*"?(\d+)', attrs, re.I)
    return max(1, min(int(m.group(1)), 50)) if m else 1


def _table_grid(table: str) -> list:
    """A table as rows of cells, where a cell spanning rows or columns fills every slot it covers.

    The spanned slots hold the same list object, so `is` tells a span from a new cell. Without
    this, "| CONSIGNEE (4 rows) | P/O NO. : |" put the next row's "ITN NO. :" under CONSIGNEE.
    """
    grid, r = [], 0
    for row_html in re.split(r"</tr>", table):
        cells = _CELL.findall(row_html)
        if not cells:
            continue
        while len(grid) <= r:
            grid.append([])
        c = 0
        for attrs, inner in cells:
            while c < len(grid[r]) and grid[r][c] is not None:
                c += 1
            cell = _cell_lines(inner)
            rs, cs = _span(attrs, "rowspan"), _span(attrs, "colspan")
            for dr in range(rs):
                while len(grid) <= r + dr:
                    grid.append([])
                row = grid[r + dr]
                row.extend([None] * (c + cs - len(row)))
                row[c:c + cs] = [cell] * cs
            c += cs
        r += 1
    width = max((len(row) for row in grid), default=0)
    return [[slot if slot is not None else [] for slot in row] + [[] for _ in range(width - len(row))]
            for row in grid]


def _text_blocks(text: str) -> list:
    """RapidOCR's text as blocks. It puts two spaces between boxes on a line, so those are cells."""
    return [{"kind": "text", "rows": [[[c] for c in re.split(r"\s{2,}", line.strip())]]}
            for line in text.splitlines() if line.strip()]


def _blocks_text(blocks: list) -> str:
    """Blocks as plain text for the review page, tables as "| cell | cell |" rows."""
    out = []
    for b in blocks:
        if b["kind"] != "table":
            out.extend(" | ".join(" / ".join(c) for c in row) for row in b["rows"])
            continue
        shown = set()
        for row in b["rows"]:
            cells = []
            for c, cell in enumerate(row):
                if c and cell is row[c - 1] and cell:
                    continue                      # the rest of a colspan
                cells.append("" if id(cell) in shown else " / ".join(cell))
                shown.add(id(cell))
            out.append("| " + " | ".join(cells) + " |")
        out.append("")
    # A loop that was cut off leaves the same line many times over.
    out = [l for i, l in enumerate(out) if i == 0 or l != out[i - 1]]
    return "\n".join(out).strip()


def _read_page(image, number: int) -> dict:
    try:
        raw, _ = unlimited_ocr2_raw(image)
        text = _blocks_text(uocr_blocks(raw))
        # Nothing but image blocks is a photo the model filed as one picture without reading
        # inside it; RapidOCR reads those.
        if len(text) >= 20:
            return {"page": number, "engine": "unlimited_ocr2", "text": text, "raw": raw}
        note = "Unlimited OCR 2 found no text on this page"
    except Exception as exc:
        logger.warning("delivery order page %d: unlimited_ocr2 failed: %s", number, exc)
        raw, note = "", f"Unlimited OCR 2 failed: {exc}"
    text, _ = _rapidocr_page(image)
    return {"page": number, "engine": "rapidocr", "text": text, "raw": raw, "note": note}


def _page_blocks(page: dict) -> list:
    return uocr_blocks(page["raw"]) if page["engine"] == "unlimited_ocr2" else _text_blocks(page["text"])


# ---------------------------------------------------------------------------- fields

def _norm(label: str) -> str:
    """'HB/L NO.' -> 'HB L', 'CUT-OFF DATE' -> 'CUT OFF DATE', 'Pickup #' -> 'PICK UP'."""
    s = re.sub(r"[^A-Z0-9]+", " ", label.upper()).strip()
    s = re.sub(r"\bCUTOFF\b", "CUT OFF", re.sub(r"\bPICKUP\b", "PICK UP", s))
    return re.sub(r"\s+(?:NO|NUMBER|NBR|NUM)$", "", s)


# Labels as _norm leaves them. A single-word label must be the whole caption; a longer one may
# sit inside a longer caption ("CARRIER BOOKING" in "CARRIER BOOKING REF"), longest first.
_LABELS = {
    "booking_number": ["BOOKING", "CARRIER BOOKING", "OUR BOOKING", "BKG", "BOOKING REF",
                       "BOOKING REFERENCE"],
    "bill_of_lading": ["MB L", "MBL", "MBOL", "MASTER B L", "MASTER BL", "MASTER BILL",
                       "MASTER BILL OF LADING", "OCEAN B L", "B L", "BL", "BOL",
                       "BILL OF LADING"],
    "house_bill": ["HB L", "HBL", "HBOL", "HOUSE B L", "HOUSE BL", "HOUSE BILL",
                   "HOUSE BILL OF LADING"],
    "reference_number": ["REF", "REFERENCE", "OUR REF", "YOUR REF", "CUSTOMER REF", "FILE",
                         "FILE REF", "JOB", "P O", "PO", "EXPORT REF", "IMPORT REF",
                         "SHIPMENT REF", "LOAD REF"],
    "steamship_line": ["CARRIER", "SSL", "STEAMSHIP LINE", "SHIPPING LINE", "LINE",
                       "OCEAN CARRIER"],
    "vessel_voyage": ["VESSEL", "VESSEL VOYAGE", "VESSEL VOY", "VSL VOY", "VESSEL NAME"],
    "voyage": ["VOYAGE", "VOY"],
    "shipper": ["SHIPPER", "SHIPPER EXPORTER", "EXPORTER"],
    "consignee": ["CONSIGNEE", "IMPORTER"],
    "commodity": ["COMMODITY", "DESCRIPTION", "DESCRIPTION OF GOODS", "GOODS"],
    "weight": ["WEIGHT", "GROSS WEIGHT", "GROSS WT", "WT", "CARGO WEIGHT"],
    "hazmat": ["DANGEROUS", "HAZ", "HAZMAT", "HAZARDOUS", "DG", "IMO", "IMDG"],
    "equipment": ["CONTAINER", "EQUIPMENT", "EQUIPMENT TYPE", "CONTAINER TYPE", "CNTR TYPE",
                  "CONTAINER SIZE", "SIZE", "SIZE TYPE"],
    "seal": ["SEAL"],
    "pickup_location": ["EMPTY PICK UP", "EMPTY RELEASE", "EMPTY RELEASE LOCATION",
                        "PICK UP", "PICK UP LOCATION", "PICK UP AT", "PICK UP FROM",
                        "AVAILABLE AT", "CONTAINER LOCATION", "LOCATION OF GOODS"],
    "delivery_location": ["CARGO PICK UP", "LOADING LOCATION", "LOAD AT", "STUFFING LOCATION",
                          "SHIPPER WAREHOUSE", "DELIVER TO", "DELIVERY TO", "DELIVERY ADDRESS",
                          "DELIVERY LOCATION", "SHIP TO"],
    "return_location": ["CARGO DELIVERY LOCATION LOADED RETURN", "CARGO DELIVERY LOCATION",
                        "LOADED RETURN", "RETURN LOADED TO", "RETURN TO", "EMPTY RETURN",
                        "RETURN EMPTY TO", "EMPTY RETURN LOCATION", "RETURN LOCATION"],
    "eta": ["ETA", "VESSEL ETA", "ARRIVAL", "ETA DATE"],
    "etd": ["ETD", "SAILING", "SAIL DATE", "DEPARTURE"],
    "last_free_day": ["LFD", "LAST FREE DAY", "LAST FREE DATE", "FREE TIME EXPIRES", "PORT LFD"],
    "earliest_return_date": ["EARLY RETURN", "ERD", "EARLIEST RETURN", "EARLIEST RECEIVING",
                             "EARLY RECEIVING"],
    "port_cutoff": ["CUT OFF", "PORT CUT OFF", "CY CUT OFF", "VESSEL CUT OFF"],
    "doc_cutoff": ["DOC CUT OFF", "DOCUMENT CUT OFF", "DOCS CUT OFF", "SI CUT OFF"],
    "appointment": ["APPOINTMENT", "APPT", "APPT DATE", "DELIVERY APPOINTMENT",
                    "DELIVERY DATE"],
    # Not NOTE/NOTES: that is how terms and conditions start ("Note: As a result of ...").
    "notes": ["REMARK", "REMARKS", "SPECIAL INSTRUCTIONS", "INSTRUCTIONS", "COMMENTS"],
    "customer_contact": ["CONTACT", "ATTN", "ATTENTION", "PREPARED BY", "ISSUED BY"],
}
# Only in the letterhead: further down the page a phone or email belongs to a terminal or
# warehouse, not to the customer who sent the order.
_LETTERHEAD_LABELS = {
    "customer_phone": ["TEL", "PHONE", "PH", "TELEPHONE", "MOBILE", "CELL"],
    "customer_email": ["EMAIL", "E MAIL"],
}
# Captions that only mean something under a section caption in the same column:
# "| CUT-OFF DATE |" over "| PORT | 11-19-2026 16:00 |" and "| DOC | 11-18-2026 14:00 |".
_SECTION_LABELS = {
    ("CUT OFF", "PORT"): "port_cutoff", ("CUT OFF", "CY"): "port_cutoff",
    ("CUT OFF", "VESSEL"): "port_cutoff", ("CUT OFF", "DOC"): "doc_cutoff",
    ("CUT OFF", "DOCS"): "doc_cutoff", ("CUT OFF", "DOCUMENT"): "doc_cutoff",
    ("CUT OFF", "SI"): "doc_cutoff",
}
_SECTIONS = ("CUT OFF",)
# A box is captioned on top, its value under it; otherwise the value follows the caption.
_BOX_FIELDS = {"shipper", "consignee", "pickup_location", "delivery_location",
               "return_location", "notes"}

_ALIAS = {label: field for field, labels in _LABELS.items() for label in labels}
_LONG_ALIASES = sorted((a for a in _ALIAS if " " in a), key=len, reverse=True)

# No digits in a caption: "Prepared by Rebecca Jiang 11-06-2026 08:21" is not a "...08" label.
_CAPTION = r"[A-Za-z][A-Za-z .#/&()'-]{0,44}?"
# A label may follow a digit directly: a photo's read can run a cell's lines together, as
# "HB/L NO.: GBI-2607389OUR BOOKING NO.: 6469269511".
_COLON_PAIR = re.compile(rf"(?:^|(?<=[\s\d]))({_CAPTION})\s*[:：](?!//)")
_CAPTION_ONLY = re.compile(rf"^({_CAPTION})\s*[:：#]?$")
_CONTAINER = re.compile(r"\b([A-Z]{4})[\s-]?(\d{6})[\s-]?(\d)\b")
_DOC_TITLE = re.compile(r"\b(ORDER|CONFIRMATION|NOTICE|BOOKING|DISPATCH|INSTRUCTIONS?|"
                        r"RELEASE|RECEIPT|INVOICE)\b", re.I)


def _field_for(label: str, section: Optional[str], letterhead: bool) -> Optional[str]:
    n = _norm(label)
    if section:
        for (sec, lab), field in _SECTION_LABELS.items():
            if lab == n and sec in section:
                return field
    if letterhead:
        for field, labels in _LETTERHEAD_LABELS.items():
            if n in labels:
                return field
    if n in _ALIAS:
        return _ALIAS[n]
    for alias in _LONG_ALIASES:
        if re.search(rf"(?:^| ){re.escape(alias)}(?: |$)", n):
            return _ALIAS[alias]
    return None


def _colon_pairs(line: str) -> list:
    """Every "LABEL: value" on a line: "TEL: 626-810-0688#203 FAX: 626-810-0399" is two."""
    found = list(_COLON_PAIR.finditer(line))
    return [(m.group(1).strip(), line[m.end():found[i + 1].start() if i + 1 < len(found) else None]
             .strip())
            for i, m in enumerate(found)]


def _caption(cell: list) -> Optional[str]:
    """The caption, when a cell's first line is nothing but one ("SHIPPER", "CONSIGNEE:")."""
    if not cell:
        return None
    m = _CAPTION_ONLY.match(cell[0])
    if m and len(m.group(1).split()) <= 7:
        return m.group(1).strip()
    return None


def _is_label(cell) -> bool:
    cap = _caption(cell or [])
    return bool(cap and _field_for(cap, None, False))


def _merge_tables(blocks: list) -> list:
    """Run consecutive tables together into one grid.

    Unlimited OCR 2 reads a photographed form, tilted, as a stack of one-row tables, so the
    box under a caption and the rows of a section otherwise land in different blocks.
    """
    out = []
    for b in blocks:
        if b["kind"] == "table" and out and out[-1]["kind"] == "table":
            out[-1] = {"kind": "table", "rows": out[-1]["rows"] + b["rows"]}
        else:
            out.append(b)
    return out


def _box_below(rows: list, r: int, c: int, done: set) -> list:
    """The lines of the box under a caption: the cells down its column until a blank or a caption.

    A box is one multi-line cell when the form is read flat, but one row per line when it is
    read from a photo.
    """
    lines, rr = [], r + 1
    while rr < min(r + 8, len(rows)):
        cell = rows[rr][c] if c < len(rows[rr]) else []
        # "| CONSIGNEE |" over "| NOTIFY |" is a blank consignee box.
        if not cell or id(cell) in done or _is_label(cell) or any(
                _field_for(label, None, False) for line in cell for label, _ in _colon_pairs(line)):
            break
        lines.extend(cell)
        done.add(id(cell))
        rr += 1
        while rr < len(rows) and c < len(rows[rr]) and rows[rr][c] is cell:
            rr += 1                               # the rest of a rowspan
    return lines


def _right_of(row: list, c: int, cell: list) -> tuple:
    """(the cell after a caption, the cell after that), past its colspan and any ":" cell."""
    rc = c + 1
    # A photo's read can give the ":" between caption and value a cell of its own.
    while rc < len(row) and (row[rc] is cell or row[rc] in ([":"], ["："])):
        rc += 1
    right = row[rc] if rc < len(row) else None
    after = rc + 1
    while after < len(row) and row[after] is right:
        after += 1
    return right, (row[after] if after < len(row) else None)


def _known_clients() -> list:
    try:
        return [r["name"] for r in _db("SELECT name FROM clients WHERE tenant_id = %s",
                                       (DEFAULT_TENANT_ID,), "all")]
    except Exception:
        logger.exception("could not load clients")
        return []


def parse_order(pages: list, clients: Optional[list] = None) -> dict:
    """Fields from the pages' cells, plus every label/value pair read, as `pairs`."""
    found, pairs = {}, []
    containers, seen = [], set()

    def put(field, value, label):
        value = re.sub(r"\s+", " ", value or "").strip(" /").lstrip(":： ")
        if value and len(label) <= 45 and len(value) <= 400:
            pairs.append({"label": label, "value": value, "field": field})
        if not value or not field:
            return
        if field == "equipment" and _CONTAINER.search(value.upper()):
            return   # "CONTAINER: TGHU1234567" is a container, found by the sweep below
        found.setdefault(field, value)

    letterhead_lines = []
    for page_index, page in enumerate(pages):
        blocks = _merge_tables(_page_blocks(page))
        first_table = next((i for i, b in enumerate(blocks) if b["kind"] == "table"),
                           len(blocks) if page["engine"] == "unlimited_ocr2" else 6)
        for bi, block in enumerate(blocks):
            letterhead = page_index == 0 and bi < first_table
            if letterhead:
                letterhead_lines.extend((block["kind"], l) for row in block["rows"]
                                        for cell in row for l in cell)
            rows = block["rows"]
            done, section = set(), {}
            roles = None
            for r, row in enumerate(rows):
                if roles is None:
                    roles = _container_columns(row)
                    if roles:
                        continue
                elif _container_row(row, roles, containers, seen):
                    continue
                for c, cell in enumerate(row):
                    if not cell or id(cell) in done:
                        continue
                    done.add(id(cell))
                    cap = _caption(cell)
                    if not cap:
                        for line in cell:
                            for label, value in _colon_pairs(line):
                                put(_field_for(label, section.get(c), letterhead), value, label)
                        continue
                    n = _norm(cap)
                    field = _field_for(cap, section.get(c), letterhead)
                    if any(s in n for s in _SECTIONS):
                        section[c] = n
                    elif field in _BOX_FIELDS:
                        section.pop(c, None)
                    right, after = _right_of(row, c, cell)
                    has_below = r + 1 < len(rows)
                    if len(cell) > 1:
                        value = " / ".join(cell[1:])
                    elif field in _BOX_FIELDS and has_below:
                        # A caption spanning rows is its own box, blank if it holds nothing else.
                        spans = c < len(rows[r + 1]) and rows[r + 1][c] is cell
                        value = "" if spans else " / ".join(_box_below(rows, r, c, done))
                    # "| WEIGHT | : | L/C | : NO |": a cell followed by a ":" cell is the next
                    # caption, not this one's value.
                    elif right is not None and not _is_label(right) and not (
                            after and after[0].startswith((":", "："))):
                        value = " / ".join(right)
                        done.add(id(right))
                    else:
                        value = ""
                    put(field, value, cap)

    # The customer is whoever sent it: the letterhead. Spelled as the client list has it when
    # one is named there.
    head = " ".join(l for _, l in letterhead_lines).upper()
    for name in sorted(clients or [], key=len, reverse=True):
        if len(name) > 3 and re.search(rf"\b{re.escape(name.upper())}\b", head):
            found["customer"] = name
            break
    else:
        candidates = [l for k, l in letterhead_lines if k == "title"] + [l for _, l in letterhead_lines]
        for line in candidates:
            if (re.search(r"[A-Za-z]{3}", line) and not _DOC_TITLE.search(line)
                    and not re.search(r"\d|@|:", line)):
                found["customer"] = line
                break
    if "customer_contact" not in found:
        m = re.search(r"\b(?:Prepared|Issued|Sent)\s+by\s*:?\s*([A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,3})",
                      " ".join(l for _, l in letterhead_lines))
        if m:
            found["customer_contact"] = m.group(1)
    if "customer_email" not in found:
        m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", head.lower())
        if m:
            found["customer_email"] = m.group(0)

    # Container numbers carry a check digit, so a sweep of everything read is safe, and it
    # catches the ones listed outside any labelled box.
    text = "\n".join(p["text"] for p in pages).upper()
    for m in _CONTAINER.finditer(text):
        number = "".join(m.groups())
        if number not in seen and iso6346_ok(number):
            seen.add(number)
            containers.append({"container_number": number, "size_type": "", "seal_number": "", "weight": ""})
    if len(containers) == 1 and found.get("seal") and not containers[0]["seal_number"]:
        containers[0]["seal_number"] = found["seal"]
    voyage = found.pop("voyage", "")
    if voyage and voyage not in found.get("vessel_voyage", ""):
        found["vessel_voyage"] = f"{found.get('vessel_voyage', '')} {voyage}".strip()
    found.pop("seal", None)

    fields = {k: found.get(k, "") for k in TEXT_FIELDS}
    fields["order_type"] = _order_type(text)
    fields["containers"] = containers
    return {"fields": fields, "pairs": pairs}


_CONTAINER_HEADS = {
    "container_number": {"CONTAINER", "CNTR", "CONTAINER ID", "EQUIPMENT ID", "UNIT"},
    "size_type": {"SIZE", "TYPE", "SIZE TYPE", "SZ TP", "EQ", "EQUIPMENT", "EQUIPMENT TYPE",
                  "CONTAINER TYPE", "CONTAINER SIZE", "CNTR TYPE"},
    "seal_number": {"SEAL"},
    "weight": {"WEIGHT", "WT", "GROSS WEIGHT", "GROSS WT", "KGS", "LBS", "WEIGHT KG",
               "WEIGHT LBS"},
}


def _container_columns(row: list) -> Optional[dict]:
    """{column: key} when a row is the header of a container list, else None."""
    roles = {}
    for c, cell in enumerate(row):
        if c and cell is row[c - 1]:
            continue
        n = _norm(" ".join(cell)) if cell else ""
        for key, heads in _CONTAINER_HEADS.items():
            if n in heads and key not in roles.values():
                roles[c] = key
                break
    return roles if "container_number" in roles.values() and len(roles) >= 2 else None


def _container_row(row: list, roles: dict, containers: list, seen: set) -> bool:
    entry = {k: " ".join(row[c]) if c < len(row) else "" for c, k in roles.items()}
    number = re.sub(r"[\s-]", "", entry.get("container_number", "")).upper()
    if not re.fullmatch(r"[A-Z]{4}\d{7}", number):
        return False
    if number not in seen:
        seen.add(number)
        containers.append({k: entry.get(k, "") for k in CONTAINER_KEYS} | {"container_number": number})
    return True


_EXPORT_WORDS = re.compile(r"\b(BOOKING CONFIRMATION|EXPORT|EMPTY PICK ?UP|CUT-? ?OFF|"
                           r"EARLY RETURN|ERD|LOADED RETURN)\b")
_IMPORT_WORDS = re.compile(r"\b(DELIVERY ORDER|IMPORT|LAST FREE|LFD|DELIVER TO|EMPTY RETURN|"
                           r"RETURN EMPTY|ARRIVAL NOTICE|FREIGHT RELEASE|CUSTOMS RELEASE|"
                           r"PICK ?UP AT)\b")


def _order_type(text: str) -> str:
    exports, imports = len(_EXPORT_WORDS.findall(text)), len(_IMPORT_WORDS.findall(text))
    if exports == imports:
        return ""
    return "export" if exports > imports else "import"


# ---------------------------------------------------------------------------- the job

def _map_fields(order_id: str, pages: list) -> None:
    parsed = parse_order(pages, _known_clients())
    _update(order_id, status="review", progress=None,
            extracted={**parsed["fields"], "pairs": parsed["pairs"]}, fields=parsed["fields"])


def _process(order_id: str) -> None:
    try:
        row = _db("SELECT stored_path FROM delivery_orders WHERE id = %s", (order_id,), "one")
        if not row:
            return
        _update(order_id, status="processing", progress="Opening the document",
                error_message=None)
        started = time.monotonic()
        path = Path(row["stored_path"])
        images, total = _load_pages(path)
        pages = []
        for i, image in enumerate(images, 1):
            _update(order_id, progress=f"Reading page {i} of {len(images)} with Unlimited OCR 2")
            flattened = False
            if path.suffix.lower() != ".pdf":
                image, flattened = flatten_photo(image)
            pages.append(_read_page(image, i) | {"flattened": flattened})
        if not any(p["text"].strip() for p in pages):
            raise RuntimeError("no text was found on any page")
        seconds = round(time.monotonic() - started, 1)
        _update(order_id, pages=pages, page_count=total, read_seconds=seconds)
        _map_fields(order_id, pages)
        logger.info("delivery order %s read in %.0fs", order_id, seconds)
    except Exception as exc:
        logger.exception("delivery order %s failed", order_id)
        try:
            _update(order_id, status="failed", progress=None, error_message=str(exc)[:1000])
        except Exception:
            logger.exception("could not record the failure of delivery order %s", order_id)


def _queue(order_id: str) -> None:
    _update(order_id, status="queued", progress="Waiting to be read", error_message=None)
    _executor.submit(_process, order_id)


# ---------------------------------------------------------------------------- HTTP

class ContainerIn(BaseModel):
    container_number: str = ""
    size_type: str = ""
    seal_number: str = ""
    weight: str = ""


OrderFields = create_model(
    "OrderFields",
    **{k: (str, "") for k in TEXT_FIELDS},
    containers=(list[ContainerIn], []),
)


class SaveRequest(BaseModel):
    fields: OrderFields


class ConfirmRequest(BaseModel):
    fields: OrderFields
    confirmed_by: Optional[str] = None


def _clean_fields(fields) -> dict:
    out = {k: str(getattr(fields, k) or "").strip()[:2000] for k in TEXT_FIELDS}
    out["containers"] = [
        {k: str(getattr(c, k) or "").strip()[:200] for k in CONTAINER_KEYS}
        | {"container_number": re.sub(r"[\s-]", "", c.container_number).upper()[:20]}
        for c in fields.containers
        if any(str(getattr(c, k) or "").strip() for k in CONTAINER_KEYS)
    ]
    return out


_LIST_COLUMNS = ("id, filename, status, progress, error_message, page_count, created_at, "
                 "updated_at, confirmed_at, confirmed_by, fields")


def _summary(row: dict) -> dict:
    f = row.pop("fields") or {}
    row["id"] = str(row["id"])
    row.update({k: f.get(k, "") for k in (
        "order_type", "customer", "booking_number", "bill_of_lading", "house_bill",
        "reference_number", "equipment", "port_cutoff", "last_free_day")})
    row["containers"] = [c.get("container_number", "") for c in f.get("containers") or []]
    return row


def _get(order_id: str) -> dict:
    try:
        uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Delivery order not found")
    row = _db("SELECT * FROM delivery_orders WHERE id = %s", (order_id,), "one")
    if not row:
        raise HTTPException(status_code=404, detail="Delivery order not found")
    return row


def register_delivery_order_routes(app, get_current_customer):
    """Attach the delivery order endpoints to `app`."""

    @app.on_event("startup")
    def _resume():
        # Anything queued or mid-read when the API last stopped was lost with its thread.
        try:
            rows = _db("SELECT id FROM delivery_orders WHERE status IN ('queued', 'processing') "
                       "ORDER BY created_at", fetch="all")
        except Exception:
            logger.exception("could not resume delivery orders")
            return
        for r in rows:
            _queue(str(r["id"]))

    @app.post("/api/v1/delivery-orders")
    def upload_delivery_order(file: UploadFile = File(...),
                              customer_id: str = Depends(get_current_customer)):
        name = Path(file.filename or "").name
        suffix = Path(name).suffix.lower()
        if suffix in (".heic", ".heif"):
            raise HTTPException(status_code=400, detail=(
                "HEIC photos can't be read yet. Send it as JPG (on an iPhone: Settings > "
                "Camera > Formats > Most Compatible), or screenshot it."))
        if suffix not in EXTS:
            raise HTTPException(status_code=400, detail=(
                f"Unsupported file type {suffix or '(none)'}. Upload a PDF or a photo "
                "(JPG, PNG, TIFF, BMP, WebP)."))
        content = file.file.read(MAX_BYTES + 1)
        if not content:
            raise HTTPException(status_code=400, detail="The file is empty")
        if len(content) > MAX_BYTES:
            raise HTTPException(status_code=400, detail="File too large (max 50MB)")

        sha = hashlib.sha256(content).hexdigest()
        existing = _db("SELECT id, status FROM delivery_orders WHERE tenant_id = %s AND sha256 = %s",
                       (DEFAULT_TENANT_ID, sha), "one")
        if existing:
            return {"id": str(existing["id"]), "status": existing["status"], "duplicate": True}

        order_id = str(uuid.uuid4())
        STORE_DIR.mkdir(parents=True, exist_ok=True)
        path = STORE_DIR / f"{order_id}{suffix}"
        path.write_bytes(content)
        _db("INSERT INTO delivery_orders (id, tenant_id, filename, stored_path, sha256, status, progress) "
            "VALUES (%s, %s, %s, %s, %s, 'queued', 'Waiting to be read')",
            (order_id, DEFAULT_TENANT_ID, name, str(path), sha))
        _executor.submit(_process, order_id)
        return {"id": order_id, "status": "queued", "duplicate": False}

    @app.get("/api/v1/delivery-orders")
    def list_delivery_orders(status: Optional[str] = None, limit: int = 500,
                             customer_id: str = Depends(get_current_customer)):
        sql = f"SELECT {_LIST_COLUMNS} FROM delivery_orders WHERE tenant_id = %s"
        params = [DEFAULT_TENANT_ID]
        if status:
            sql += " AND status = ANY(%s)"
            params.append(status.split(","))
        sql += " ORDER BY created_at DESC LIMIT %s"
        params.append(max(1, min(limit, 2000)))
        rows = [_summary(r) for r in _db(sql, params, "all")]
        counts = {r["status"]: r["n"] for r in _db(
            "SELECT status, count(*) AS n FROM delivery_orders WHERE tenant_id = %s GROUP BY status",
            (DEFAULT_TENANT_ID,), "all")}
        return {"orders": rows, "counts": counts}

    @app.get("/api/v1/delivery-orders/clients")
    def delivery_order_clients(customer_id: str = Depends(get_current_customer)):
        """Client names, offered as suggestions for the customer field."""
        return {"clients": sorted(_known_clients())}

    @app.get("/api/v1/delivery-orders/{order_id}")
    def get_delivery_order(order_id: str, customer_id: str = Depends(get_current_customer)):
        row = _get(order_id)
        row.pop("stored_path")
        row["id"] = str(row["id"])
        row["tenant_id"] = str(row["tenant_id"])
        for p in row.get("pages") or []:
            p.pop("raw", None)
        return row

    @app.get("/api/v1/delivery-orders/{order_id}/file")
    def get_delivery_order_file(order_id: str, customer_id: str = Depends(get_current_customer)):
        from fastapi.responses import FileResponse

        path = Path(_get(order_id)["stored_path"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="File not found")
        media = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".png": "image/png", ".tif": "image/tiff", ".tiff": "image/tiff",
                 ".bmp": "image/bmp", ".webp": "image/webp"}
        return FileResponse(str(path), media_type=media.get(path.suffix.lower(),
                                                            "application/octet-stream"))

    @app.put("/api/v1/delivery-orders/{order_id}")
    def save_delivery_order(order_id: str, request: SaveRequest,
                            customer_id: str = Depends(get_current_customer)):
        row = _get(order_id)
        if row["status"] not in ("review", "confirmed"):
            raise HTTPException(status_code=409, detail=f"It is still {row['status']}")
        _update(order_id, fields=_clean_fields(request.fields))
        return {"success": True}

    @app.post("/api/v1/delivery-orders/{order_id}/confirm")
    def confirm_delivery_order(order_id: str, request: ConfirmRequest,
                               customer_id: str = Depends(get_current_customer)):
        row = _get(order_id)
        if row["status"] not in ("review", "confirmed"):
            raise HTTPException(status_code=409, detail=f"It is still {row['status']}")
        fields = _clean_fields(request.fields)
        if not fields["customer"]:
            raise HTTPException(status_code=422, detail="Enter the customer before confirming")
        if not (fields["booking_number"] or fields["bill_of_lading"] or fields["house_bill"]
                or fields["reference_number"] or fields["containers"]):
            raise HTTPException(status_code=422, detail=(
                "Enter a booking number, B/L, reference or container before confirming"))
        _db("UPDATE delivery_orders SET fields = %s, status = 'confirmed', "
            "confirmed_at = COALESCE(confirmed_at, now()), confirmed_by = %s WHERE id = %s",
            (json.dumps(fields), (request.confirmed_by or "")[:200] or None, order_id))
        return {"success": True}

    @app.post("/api/v1/delivery-orders/{order_id}/reread")
    def reread_delivery_order(order_id: str, ocr: bool = True,
                              customer_id: str = Depends(get_current_customer)):
        """Read the document again; with ocr=false, only map the stored read to fields again."""
        row = _get(order_id)
        # A confirmed order is someone's checked work; a fresh read would replace it.
        if row["status"] == "confirmed":
            raise HTTPException(status_code=409, detail="Confirmed orders are not re-read")
        if row["status"] in ("queued", "processing"):
            return {"success": True, "status": row["status"]}
        if not ocr and row["pages"]:
            _map_fields(order_id, row["pages"])
            return {"success": True, "status": "review"}
        _queue(order_id)
        return {"success": True, "status": "queued"}

    @app.delete("/api/v1/delivery-orders/{order_id}")
    def delete_delivery_order(order_id: str, customer_id: str = Depends(get_current_customer)):
        row = _get(order_id)
        _db("DELETE FROM delivery_orders WHERE id = %s", (order_id,))
        Path(row["stored_path"]).unlink(missing_ok=True)
        return {"success": True}
