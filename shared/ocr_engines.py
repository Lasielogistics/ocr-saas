"""Full-page OCR engines: what ingest reads with, and the re-run options on the review page.

Ingest reads every page with INGEST_ENGINE, classifies it, and re-reads it with the engine
its issuer needs when that differs (INGEST_ENGINE_BY_LOCATION). It used to be tesseract
alone: processor.py tries Surya first, but the installed Surya no longer has the API it
calls, so it fell back every time.

Measured on one PTSC EIR page at 200dpi on this host:
    tesseract  0.2s   (cheap; struggles on faint thermal-printed gate tickets)
    rapidocr   0.5s   (reads field crops 82.5% correctly vs tesseract's 70%, see zone_ocr)
    vision    ~11s    (Qwen3.5-4B on Lemonade; best on bad scans, far too slow for bulk)
"""
import base64
import html
import io
import json
import logging
import os
import re
import zlib
from pathlib import Path

logger = logging.getLogger(__name__)

# Shown in the UI's menus, in this order.
OCR_TYPES = {
    "tesseract": {
        "label": "Tesseract",
        "description": "Full re-read with the ingest engine. Fast.",
        "seconds_per_page": 0.3,
    },
    "rapidocr": {
        "label": "RapidOCR",
        "description": "Full re-read with RapidOCR. Usually more accurate than Tesseract, still fast.",
        "seconds_per_page": 0.6,
    },
    "vision": {
        "label": "Vision model",
        "description": "Full re-read by the local vision LLM. Best on poor scans, about 11s a page.",
        "seconds_per_page": 11,
    },
    "unlimited_ocr2": {
        "label": "Unlimited OCR 2",
        "description": "Baidu's 3B document-OCR model on its own llama.cpp server. Strong on dense forms and tables.",
        "seconds_per_page": 8,
    },
    "reclassify": {
        "label": "Reclassify only",
        "description": "Keep the current text; re-run issuer/transaction classification.",
        "seconds_per_page": 0.05,
    },
}

ENGINES = ("tesseract", "rapidocr", "vision", "unlimited_ocr2")

# RapidOCR is the first read: printed terminal forms read better than with tesseract at
# about the same cost. A LASIE POD is filled in by hand, which only Unlimited OCR 2 reads
# well, so once the first read has recognised its header it is read again, slowly.
INGEST_ENGINE = os.getenv("OCR_INGEST_ENGINE", "rapidocr")
INGEST_ENGINE_BY_LOCATION = {"lasie_form": "unlimited_ocr2"}

# Unlimited-OCR-2 needs a patched llama.cpp (mainline cannot load it, so neither can
# Lemonade). It runs as its own llama-server on the host: see
# /data/projects/unlimited-ocr-2/README.md.
UNLIMITED_OCR_API_BASE = os.getenv("UNLIMITED_OCR_API_BASE", "http://172.17.0.1:8091/v1")

# Bulk scopes. Human-verified or completed documents are deliberately never in one: a bulk
# re-run must not be able to undo review work.
SCOPES = {
    "stuck_failed": {
        "label": "Stuck or failed",
        "description": "Failed, or queued/processing for over 15 minutes with no result.",
        "where": "(status = 'failed' OR (status IN ('pending', 'queued', 'processing') "
                 "AND updated_at < now() - interval '15 minutes'))",
    },
    "needs_review": {
        "label": "Flagged for review",
        "description": "Documents the classifier could not place confidently.",
        "where": "needs_manual_review AND status NOT IN ('verified', 'completed')",
    },
    "unreviewed": {
        "label": "All unreviewed",
        "description": "Every document not yet verified or completed by a person.",
        "where": "status NOT IN ('verified', 'completed')",
    },
}
SCOPE_BASE_WHERE = "tenant_id = %s AND completed_at IS NULL"


def resolve_any_path(job_id: str) -> Path:
    """Find a job's file in processed/, pending/<customer>/ or review/.

    zone_ocr.resolve_document_path covers the first two. A document that failed at ingest
    had its file moved to review/failed_<job_id>.<ext>, and those are exactly the ones a
    "stuck or failed" re-run is for.
    """
    from shared.storage import get_storage
    from shared.zone_ocr import resolve_document_path

    try:
        return resolve_document_path(job_id)
    except FileNotFoundError:
        review = sorted(get_storage().review_path.glob(f"*_{job_id}.*"))
        if review:
            return review[0]
        raise


def page_text(image, engine: str) -> tuple[str, float, list]:
    """Read one page image. Returns (text, confidence, fields). Raises if the engine fails.

    fields are ones the engine read straight off the page's structure, in the extractor's
    {"name", "value", "confidence"} shape; only Unlimited OCR 2 produces any.
    """
    if engine == "tesseract":
        import pytesseract
        # Same fixed confidence ingest records; tesseract has no page-level score.
        return pytesseract.image_to_string(image), 0.85, []
    if engine == "rapidocr":
        return (*_rapidocr_page(image), [])
    if engine == "vision":
        return (*_vision_page(image), [])
    if engine == "unlimited_ocr2":
        return _unlimited_ocr2_page(image)
    raise ValueError(f"unknown OCR engine: {engine}")


def _jpeg_b64(image, max_side: int) -> str:
    img = image.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _unlimited_ocr2_page(image) -> tuple[str, float, list]:
    out, looped = unlimited_ocr2_raw(image)
    text, fields = _blocks_to_text(out)
    if not text and (looped or _UOCR_BLOCK.search(out)):
        # The model answered but left nothing usable: either nothing but image blocks - a
        # photo of a document, which it files as one picture and does not read inside - or
        # a loop from its very first block. RapidOCR reads photos fine.
        logger.info("unlimited_ocr2: nothing usable (%s), reading with rapidocr",
                    "loop" if looped else "image only")
        text, confidence = _rapidocr_page(image)
        return text, confidence, []
    if not text:
        raise RuntimeError("Unlimited OCR 2 returned no text")
    return text, 0.85, fields


def unlimited_ocr2_raw(image) -> tuple[str, bool]:
    """One page through Unlimited OCR 2: (raw block output, whether a loop was cut off).

    The raw output keeps the layout blocks and the tables' cells, which _blocks_to_text
    flattens. delivery_orders needs those cells, to tell a blank box from the full one beside it.
    """
    import httpx

    # The prompt must be exactly "<PAGE><image>Multi page parsing." - the model locates page
    # boundaries from that token sequence. The chat template drops the <PAGE>, so it goes in
    # as its own text part; and the trailing text is required, since an image-only prompt
    # trips an empty-batch assert in the patched server and kills it. 2048px on the long
    # side keeps a letter page near the ~300dpi the model was trained on.
    #
    # The model degenerates in ways Baidu's own server suppresses with an n-gram logit
    # processor llama.cpp does not have: counting runs ("1. 2. 3. ... 99." off a page footer)
    # and, on blank forms, endless empty "<tr><td></td>...</tr>" rows that run to the token
    # cap (6000 tokens, ~110s on a carrier bill). So the output is streamed and cut off once
    # it starts looping. The DRY sampler stops both too, but it also penalises legitimate
    # repeats and corrupted "AIMZ845458" to "AIIMZ845458" on the second row of a gate ticket,
    # so it is not used.
    #
    # cache_prompt off: the patch derives page positions from the slot's token history, and
    # reusing the previous request's cached prefix made the same page read differently from
    # one run to the next (once as nothing but an empty table). Uncached it is deterministic.
    raw = []
    body = {
        "temperature": 0,
        "max_tokens": 4000,
        "stream": True,
        "cache_prompt": False,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "<PAGE>"},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/jpeg;base64,{_jpeg_b64(image, 2048)}"}},
                {"type": "text", "text": "Multi page parsing."},
            ],
        }],
    }
    with httpx.stream("POST", f"{UNLIMITED_OCR_API_BASE}/chat/completions",
                      json=body, timeout=300.0) as resp:
        resp.raise_for_status()
        since_check = 0
        looped = False
        for line in resp.iter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            delta = json.loads(line[6:])["choices"][0].get("delta", {}).get("content")
            if not delta:
                continue
            raw.append(delta)
            since_check += len(delta)
            if since_check > 300:
                since_check = 0
                if _looping("".join(raw)):
                    # Closing the stream cancels generation server-side.
                    logger.info("unlimited_ocr2: stopped a repetition loop")
                    looped = True
                    break

    out = "".join(raw)
    if looped:
        # Drop the loop itself: a counting run outright, otherwise the window that tripped
        # the check (anything repeated before it is collapsed in _blocks_to_text).
        trimmed = _COUNTING_TAIL.sub("", out)
        out = trimmed if trimmed != out else re.sub(r"<[^>]*$", "", out[:-1500])
    return out, looped


_COUNTING_RUN = re.compile(r"(?:\b\d{1,3}\.\s*){25,}$")
_COUNTING_TAIL = re.compile(r"(?:\b\d{1,3}\.\s*){3,}$")


def _looping(out: str) -> bool:
    """True once the output's tail is degenerate.

    Empty-row loops compress ~28:1; thirty genuinely similar container rows only ~7:1.
    Counting runs barely compress (~2.5:1), so they get their own pattern.
    """
    if _COUNTING_RUN.search(out[-400:]):
        return True
    tail = out[-1500:].encode()
    return len(tail) >= 1500 and len(tail) / len(zlib.compress(tail)) > 12


_UOCR_BLOCK = re.compile(r"<BLOCK>(\w+)\[[\d,\s]+\]<FORK>")
_UOCR_BR = re.compile(r"<br\s*/?>", re.I)


def _blocks_to_text(raw: str) -> tuple[str, list]:
    """Flatten Unlimited-OCR-2's layout output into reading-order text, plus captioned fields.

    The model returns "<BLOCK>type[x1, y1, x2, y2]<FORK>content" per layout block, tables
    as HTML. The extractor and classifier work on lines, so a table row becomes one line
    with its cells two spaces apart - the same shape RapidOCR's rebuilt lines have.

    A form's boxes often come back as cells of "CAPTION<br/>value" instead. Those rows put
    each cell on its own line, caption then value, so "CHASSIS NO" never runs into
    "PTCH 027567". Captioned cells, either layout, also become fields directly (_cell_fields).
    """
    raw = re.sub(r"</?PAGE>", "", raw)
    lines, fields = [], []
    for chunk in _UOCR_BLOCK.split(raw)[2::2]:
        if "<table" in chunk:
            for row in re.split(r"</tr>", chunk):
                cells = []
                for c in re.split(r"<t[dh][^>]*>", row):
                    parts = [html.unescape(re.sub(r"<[^>]+>", "", p)).strip()
                             for p in _UOCR_BR.split(c)]
                    if any(parts):
                        cells.append([p for p in parts if p])
                if any(len(c) > 1 for c in cells):
                    lines.extend(" ".join(c) for c in cells)
                elif cells:
                    lines.append("  ".join(c[0] for c in cells))
                for c in cells:
                    fields.extend(_cell_fields(c))
        else:
            chunk = html.unescape(re.sub(r"<[^>]+>", "", chunk)).strip()
            if chunk:
                lines.append(chunk)
    # A loop that was cut off leaves the same line many times over.
    lines = [l for i, l in enumerate(lines) if i == 0 or l != lines[i - 1]]
    return "\n".join(lines), fields


# Captions that only mean something as the whole caption of a form box. As substrings of a
# page line ("to", "from") they would match anything, which is why auto_box's on-page list
# does not have them.
_BOX_CAPTIONS = {
    "from": "pickup_location",
    "to": "delivery_location",
    "time arrived": "gate_in",
    "time departed": "gate_out",
    "load/seal": "seal_number",
}
# A size box prints every option ("SIZE: 20 40 45 53") for the driver to circle, and the
# model cannot see the circle. One size is an answer; the printed list is not.
_SIZE_SHAPE = re.compile(r"^\d{2}'?\s?[A-Z]{0,4}$")
_captions = None
_caption_re = None


def _norm_caption(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower()).strip(" :#.")


def _caption_table():
    global _captions, _caption_re
    if _captions is None:
        from shared.auto_box import FIELD_LABELS_ON_PAGE
        _captions = {}
        for name, aliases in FIELD_LABELS_ON_PAGE.items():
            for a in aliases:
                _captions.setdefault(_norm_caption(a), name)
        _captions.update(_BOX_CAPTIONS)
        # Longest first, so "time arrived" wins over "time" and "container #" over "container".
        alts = sorted(_captions, key=len, reverse=True)
        _caption_re = re.compile(
            r"^(" + "|".join(re.escape(c).replace(r"\ ", r"\s+") for c in alts) + r")"
            r"(?![a-z0-9])\s*([:#.]?)\s*(.*)$",
            re.I,
        )
    return _captions, _caption_re


def _cell_fields(parts: list) -> list:
    """Fields from one form box, whichever way the model laid it out.

    The same LASIE form comes back as "CHASSIS NO<br/>PTCH 027567" on one scan and
    "CHASSIS NO 290546" on the next, so a caption is taken either as a part of its own
    followed by the value part, or as the start of a part. In the inline case a caption
    with no ":" or "#" after it, and not itself a "... no"/"... #", only counts when the
    value has its field's exact shape: otherwise a cell reading "Consignee must unload..."
    would make "must unload" a delivery location.
    """
    from shared.zone_ocr import FIELD_MAX_LEN, FIELD_PATTERNS, normalize_value

    captions, caption_re = _caption_table()
    out, seen = [], set()
    for i, part in enumerate(parts):
        m = caption_re.match(part)
        if not m:
            continue
        name = captions[_norm_caption(m.group(1))]
        value, sep = m.group(3).strip(), m.group(2)
        if not value:
            if i + 1 >= len(parts) or caption_re.match(parts[i + 1]):
                continue
            value = parts[i + 1]
        elif not sep and not re.search(r"(?:\bno|#|number)$", m.group(1), re.I) \
                and name not in FIELD_PATTERNS:
            continue

        value = normalize_value(name, value)
        pattern = FIELD_PATTERNS.get(name)
        if (not value or name in seen or len(value) > FIELD_MAX_LEN.get(name, 64)
                or (pattern and not pattern.search(value.upper()))
                or (name == "container_size" and not _SIZE_SHAPE.match(value.upper()))
                or (name == "container_number" and not iso6346_ok(value))):
            continue
        seen.add(name)
        out.append({"name": name, "value": value, "confidence": 0.85})
    return out


_ISO6346_LETTERS = {c: v for c, v in zip(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    [10, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32,
     34, 35, 36, 37, 38])}


def iso6346_ok(value: str) -> bool:
    """Container numbers carry a check digit. A misread ("OWEO2312426" for OUEU2312426)
    almost always breaks it, and then the regex extractor or a zone may still have it right."""
    v = value.upper()
    if not re.fullmatch(r"[A-Z]{4}\d{7}", v):
        return False
    total = sum((_ISO6346_LETTERS[c] if c.isalpha() else int(c)) * 2 ** i
                for i, c in enumerate(v[:10]))
    return total % 11 % 10 == int(v[10])


_rapid = None


def _rapidocr_page(image) -> tuple[str, float]:
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    global _rapid
    if _rapid is None:
        _rapid = RapidOCR()
    result, _ = _rapid(np.array(image.convert("RGB")))
    if not result:
        return "", 0.0

    # RapidOCR returns one entry per detected text box. Rebuild reading order: group boxes
    # whose vertical centres sit within half a line height of each other, left to right.
    boxes = []
    for quad, text, score in result:
        ys = [p[1] for p in quad]
        boxes.append((min(ys), max(ys), min(p[0] for p in quad), text, float(score)))
    boxes.sort(key=lambda b: (b[0] + b[1]) / 2)
    heights = sorted(b[1] - b[0] for b in boxes)
    tol = max(heights[len(heights) // 2] / 2, 4)

    lines, current, current_y = [], [], None
    for b in boxes:
        y = (b[0] + b[1]) / 2
        if current and abs(y - current_y) > tol:
            lines.append(current)
            current = []
        if not current:
            current_y = y
        current.append(b)
    if current:
        lines.append(current)

    text = "\n".join("  ".join(b[3] for b in sorted(line, key=lambda b: b[2])) for line in lines)
    return text, sum(b[4] for b in boxes) / len(boxes)


def _vision_page(image) -> tuple[str, float]:
    import httpx
    from shared.zone_ocr import LEMONADE_API_BASE, LEMONADE_VISION_MODEL

    b64 = _jpeg_b64(image, 1600)

    # enable_thinking=false: Qwen3.5 otherwise spends the whole budget in reasoning_content
    # and returns an empty `content`.
    resp = httpx.post(
        f"{LEMONADE_API_BASE}/chat/completions",
        timeout=180.0,
        json={
            "model": LEMONADE_VISION_MODEL,
            "temperature": 0,
            "max_tokens": 3072,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": (
                        "Transcribe all text on this shipping document page, line by line, "
                        "top to bottom, left to right. Output only the text, with no "
                        "commentary and no markdown.")},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }],
        },
    )
    resp.raise_for_status()
    content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
    if not content:
        raise RuntimeError("vision model returned no text")
    return content, 0.80
