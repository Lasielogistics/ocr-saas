"""Zone OCR: read one rectangle of a document instead of the whole page.

The review UI lets a human drag a box around a value and have just that region OCR'd. The
box is remembered per (location, field_name) as a "zone template" - keyed on the issuer,
because the issuer is the layout - so the next document on that same form gets its fields
filled from the same coordinates.

Coordinates are normalized fractions of the page (0..1, x/y at the top-left). The browser
divides mouse pixels by the rendered canvas size, this module multiplies by the rasterized
page size, and neither side has to know the other's scale or DPI.

Lives in shared/ because it is bind-mounted into both tms-ocr-api and tms-ocr-worker, so the
review endpoints, the ingest pipeline and the backfill task all run the same code, and tuning
it needs a container restart rather than an image rebuild.

Heavy imports (pytesseract, pdf2image, httpx) are deliberately function-local: importing this
module must stay cheap enough that the worker can do it unconditionally.
"""
import functools
import io
import logging
import math
import os
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Rasterization DPI. Matches worker/processor.py and shared/storage.py so that a zone drawn
# in the review UI lands on the same pixels the pipeline would have OCR'd.
RENDER_DPI = int(os.getenv("OCR_ZONE_DPI", "200"))

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://tms:tms_secret_password@tms-postgres:5432/tms_main",
)
DEFAULT_TENANT_ID = os.getenv("TMS_TENANT_ID", "00000000-0000-0000-0000-000000000001")

LEMONADE_API_BASE = os.getenv("LEMONADE_API_BASE", "http://172.17.0.1:8000/api/v1")
LEMONADE_VISION_MODEL = os.getenv("LEMONADE_VISION_MODEL", "Qwen3.5-4B-GGUF")

# The exact field vocabulary DOC_FIELDS renders in ui/ocr_review.html. Anything outside this
# set, or not shaped like a reviewer's custom field (CUSTOM_FIELD_RE), is rejected before it
# reaches SQL.
ALLOWED_ZONE_FIELDS = frozenset({
    "container_number", "chassis_number", "seal_number", "terminal", "vessel_voyage",
    "gate_in", "gate_out", "driver_name", "notes", "invoice_number", "amount", "date",
    "time", "company", "receipt_number", "reference_number", "rate", "fuel_type",
    "location", "weight", "load_number", "pickup_location", "delivery_location",
    "appointment_date", "appointment_time", "yard_location", "scac", "steamship_line",
    "license_plate", "transaction_type", "container_size", "booking_number",
})

# A zone is only meaningful for a type whose pages share a layout. "unknown" is the single
# largest bucket in the corpus and holds documents of every shape; a template keyed on it
# would be averaged noise applied to unrelated paperwork.
BLOCKED_DOC_TYPES = frozenset({"", "unknown", "new"})
# A zone belongs to a form, and the issuer is what identifies the form. "unknown" means the
# classifier could not tell which form this is, so there is nothing to key a rectangle on.
BLOCKED_LOCATIONS = frozenset({"", "unknown", "new", "none"})

DOC_TYPE_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def validate_location(location: Optional[str]) -> str:
    """Zone templates are keyed on the issuer, because the issuer is the layout."""
    loc = (location or "").strip().lower()
    if loc in BLOCKED_LOCATIONS:
        raise ZoneError(
            f"zones are keyed on the issuer, and this document's is {loc or 'unset'!r} - "
            "set the location first"
        )
    if not DOC_TYPE_RE.match(loc):
        raise ZoneError(f"invalid location: {location!r}")
    return loc

# Human-readable names, used to tell the vision model what it is looking at.
FIELD_LABELS = {
    "container_number": "container number", "chassis_number": "chassis number",
    "seal_number": "seal number", "terminal": "terminal name",
    "vessel_voyage": "vessel and voyage", "gate_in": "gate-in timestamp",
    "gate_out": "gate-out timestamp", "driver_name": "driver name", "notes": "notes",
    "invoice_number": "invoice number", "amount": "dollar amount", "date": "date",
    "time": "time of day", "company": "company name", "receipt_number": "receipt number",
    "reference_number": "reference number", "rate": "rate", "fuel_type": "fuel type",
    "location": "location", "weight": "weight", "load_number": "load number",
    "pickup_location": "pickup location", "delivery_location": "delivery location",
    "appointment_date": "appointment date", "appointment_time": "appointment time",
    "yard_location": "yard location", "scac": "carrier SCAC code",
    # Spelled out, because the page also carries the drayage carrier and a bare
    # "steamship line" invites the model to read whichever company name is nearest.
    "steamship_line": "steamship line - the ocean carrier, not the trucking company",
    "license_plate": "truck license plate",
    # Both spelled out with examples: the model has to pick a printed code out of a
    # crop, and "size" alone invites it to answer with a weight or a lane number.
    "transaction_type": "transaction type, such as LOAD OUT or EMPTY IN",
    "container_size": "container size or ISO type code, such as 45G1 or 40HC",
    "booking_number": "booking number",
}

# Shape a correct value has. Used both to decide whether Tesseract's answer is plausible and
# to score the vision model's answer. A field absent from this map has no format expectation.
FIELD_PATTERNS = {
    "container_number": re.compile(r"[A-Z]{4}\d{7}"),
    "chassis_number": re.compile(r"[A-Z]{4}\d{6,7}"),
    "amount": re.compile(r"\d"),
    "rate": re.compile(r"\d"),
    "weight": re.compile(r"\d"),
    # Terminals print dates as 06-Jan-2026 as often as 01/06/2026, so a purely numeric
    # pattern rejects perfectly good values. Values are upper-cased before matching.
    "date": re.compile(
        r"\d{1,4}[-/.\s](?:\d{1,2}|[A-Z]{3,9})[-/.\s]\d{2,4}"
        r"|[A-Z]{3,9}\s+\d{1,2},?\s+\d{2,4}"
    ),
    "appointment_date": re.compile(
        r"\d{1,4}[-/.\s](?:\d{1,2}|[A-Z]{3,9})[-/.\s]\d{2,4}"
        r"|[A-Z]{3,9}\s+\d{1,2},?\s+\d{2,4}"
    ),
    "time": re.compile(r"\d{1,2}:\d{2}"),
    # A SCAC is exactly a 2-4 letter code once extracted, so anchor it - an unanchored
    # pattern would match a fragment of any word and wave junk through the gate.
    "scac": re.compile(r"^[A-Z]{2,4}$"),
    "appointment_time": re.compile(r"\d{1,2}:\d{2}"),
    "gate_in": re.compile(r"\d"),
    "gate_out": re.compile(r"\d"),
}

# Longest a field's value can plausibly be. A vision model that loses the thread emits
# repetition ("IOOO000000000...", 48 chars), which satisfies a container-number regex by
# accident because the pattern only has to match *somewhere* in the string.
FIELD_MAX_LEN = {
    "container_number": 15, "chassis_number": 15, "seal_number": 20,
    "date": 24, "appointment_date": 24, "time": 12, "appointment_time": 12,
    "gate_in": 28, "gate_out": 28, "amount": 20, "rate": 20, "weight": 20,
    "invoice_number": 32, "receipt_number": 32, "reference_number": 40,
    "fuel_type": 24, "load_number": 32, "vessel_voyage": 48, "terminal": 64,
    "company": 64, "driver_name": 48, "location": 64, "scac": 4, "steamship_line": 48,
    "license_plate": 16, "transaction_type": 32, "container_size": 12,
    "pickup_location": 96, "delivery_location": 96, "yard_location": 48,
    "booking_number": 32,
}

# Fields whose value is exactly one token of a known shape, so anything else inside the box
# is noise rather than part of the answer.
_EXACT_SHAPE_FIELDS = frozenset({"container_number", "chassis_number", "scac"})

TESSERACT_MIN_CONFIDENCE = 0.70
DEFAULT_LLM_BUDGET = 3


class ZoneError(ValueError):
    """Bad zone input. Callers turn this into a 422."""


# --------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------

# A field a reviewer added to one document ("Booking" on a LASIE POD). The review page slugs
# its name to this shape before it ever reaches the API, and it is only ever a bound SQL
# parameter, so it deserves a box like any field on the fixed list.
CUSTOM_FIELD_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def validate_field_name(field_name: str) -> str:
    if field_name not in ALLOWED_ZONE_FIELDS and not CUSTOM_FIELD_RE.match(field_name or ""):
        raise ZoneError(f"unknown field_name: {field_name!r}")
    return field_name


def validate_document_type(document_type: Optional[str]) -> str:
    dt = (document_type or "").strip().lower()
    if dt in BLOCKED_DOC_TYPES:
        raise ZoneError(
            f"zones are not kept for document_type {dt!r} - pick a specific type first"
        )
    if not DOC_TYPE_RE.match(dt):
        raise ZoneError(f"invalid document_type: {document_type!r}")
    return dt


def validate_rect(rect: dict) -> dict:
    try:
        x, y = float(rect["x"]), float(rect["y"])
        w, h = float(rect["w"]), float(rect["h"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ZoneError("rect must have numeric x, y, w, h") from exc
    if not (w > 0 and h > 0):
        raise ZoneError("rect width and height must be positive")
    if x < 0 or y < 0 or x + w > 1.0001 or y + h > 1.0001:
        raise ZoneError("rect must lie within the page (normalized 0..1)")
    return {"x": x, "y": y, "w": w, "h": h}


# --------------------------------------------------------------------------------------
# Files and rasterization
# --------------------------------------------------------------------------------------

def resolve_document_path(job_id: str) -> Path:
    """Find a job's file regardless of extension.

    The original endpoint assumed ``{job_id}.pdf``, which 404s every document that was
    uploaded as an image. Glob instead, preferring PDF when a job somehow has both.
    """
    from shared.storage import get_storage

    if not re.match(r"^[A-Za-z0-9_.-]{1,128}$", job_id or ""):
        raise ZoneError(f"invalid job_id: {job_id!r}")

    storage = get_storage()
    candidates: list[Path] = sorted(storage.processed_path.glob(f"{job_id}.*"))
    if not candidates and storage.pending_path.is_dir():
        for cust_dir in storage.pending_path.iterdir():
            if cust_dir.is_dir():
                candidates.extend(sorted(cust_dir.glob(f"{job_id}.*")))

    if not candidates:
        raise FileNotFoundError(f"no file on disk for job {job_id}")

    candidates.sort(key=lambda p: (p.suffix.lower() != ".pdf", p.name))
    return candidates[0]


@functools.lru_cache(maxsize=4)
def _render_page_cached(path_str: str, mtime_ns: int, page_number: int, dpi: int):
    """Rasterize one page. Cached because applying N zones must not re-render N times."""
    from PIL import Image

    path = Path(path_str)
    if path.suffix.lower() == ".pdf":
        from pdf2image import convert_from_path

        pages = convert_from_path(
            str(path), dpi=dpi, first_page=page_number, last_page=page_number
        )
        if not pages:
            raise ZoneError(f"page {page_number} not found in {path.name}")
        return pages[0].convert("RGB")

    return Image.open(str(path)).convert("RGB")


def render_page(path: Path, page_number: int = 1, dpi: int = RENDER_DPI):
    """Raw rasterized page.

    Deliberately NOT run through ImagePreprocessor: its deskew rotates the whole image and
    its resize downscales large scans, either of which silently invalidates every stored
    coordinate. Enhancement happens on the crop instead.
    """
    return _render_page_cached(str(path), path.stat().st_mtime_ns, int(page_number), int(dpi))


def crop_normalized(img, rect: dict, pad_frac: float = 0.02, min_pad_px: int = 4):
    """Normalized rectangle -> cropped tile, with a little padding.

    Padding is cheap insurance: Tesseract reads a character that touches the crop edge far
    worse than it reads one with a couple of pixels of margin.
    """
    W, H = img.width, img.height
    x0, y0 = rect["x"] * W, rect["y"] * H
    x1, y1 = (rect["x"] + rect["w"]) * W, (rect["y"] + rect["h"]) * H

    pad_x = max(min_pad_px, pad_frac * (x1 - x0))
    pad_y = max(min_pad_px, pad_frac * (y1 - y0))

    box = (
        int(max(0, x0 - pad_x)), int(max(0, y0 - pad_y)),
        int(min(W, x1 + pad_x)), int(min(H, y1 + pad_y)),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        raise ZoneError("rect collapsed to an empty crop")
    return img.crop(box), box


def upscale_for_ocr(crop):
    """Grayscale, upscale and autocontrast the tile.

    Tesseract wants roughly 30px of x-height. Gate tickets scanned at 200 DPI give it half
    that, and upscaling before recognition is the single largest accuracy win available here.
    """
    from PIL import Image, ImageOps

    k = max(2, min(4, math.ceil(110 / max(1, crop.height))))
    out = crop.resize((crop.width * k, crop.height * k), Image.LANCZOS)
    return ImageOps.autocontrast(out.convert("L"))


# --------------------------------------------------------------------------------------
# Recognition
# --------------------------------------------------------------------------------------

def tesseract_region(crop, psm: int = 7) -> tuple[str, float, int]:
    """OCR a tile and return (text, confidence, word_count).

    Uses image_to_data rather than image_to_string specifically to get a real confidence.
    The pipeline's existing 0.85 is a hardcoded constant, not a measurement.
    """
    import pytesseract
    from pytesseract import Output

    data = pytesseract.image_to_data(
        crop, config=f"--psm {psm} -l eng", output_type=Output.DICT
    )

    words, confs = [], []
    for text, conf in zip(data.get("text", []), data.get("conf", [])):
        text = (text or "").strip()
        try:
            conf = float(conf)
        except (TypeError, ValueError):
            continue
        # Tesseract emits -1 for boxes it found no text in.
        if text and conf >= 0:
            words.append(text)
            confs.append(conf)

    if not words:
        return "", 0.0, 0
    return " ".join(words), sum(confs) / len(confs) / 100.0, len(words)


def is_trustworthy_unattended(field_name: str, value: str, confidence: float,
                              engine: str) -> bool:
    """Is this reading good enough to write with nobody looking at it?

    A confidence threshold alone does not work here. `vision_llm` reports a flat 0.75 for
    anything it manages to read, so any floor at or below that passes every vision result,
    including one read off a document whose layout the template does not fit.

    The real signal is whether the value has the shape the field is supposed to have - which
    is already computed, since vision scores 0.90 exactly when the pattern matched. So for a
    field with an expected format, demand the format. For one without (terminal, notes,
    company), fall back to requiring a confident tesseract reading, because a vision reading
    of free text carries no check at all.
    """
    if engine not in ("tesseract", "vision_llm"):
        return False
    value = (value or "").strip()
    if not value:
        return False
    if len(value) > FIELD_MAX_LEN.get(field_name, 128):
        return False

    pattern = FIELD_PATTERNS.get(field_name)
    if pattern:
        return bool(pattern.search(value.upper()))
    return engine == "tesseract" and confidence >= TESSERACT_MIN_CONFIDENCE


# If a template really fits a document, most of its zones produce well-shaped values. When
# most of them fail, the document is not the layout the template was drawn on, and
# the handful that happen to validate are coincidence rather than signal - so the whole pass
# is discarded rather than cherry-picked.
LAYOUT_MATCH_MIN_RATIO = 0.5


def filter_trustworthy(results: dict, expected_fields=None) -> tuple[dict, str]:
    """Keep only readings safe to write unattended. Returns (kept, reason_if_all_dropped).

    `expected_fields` is every field the template defines. It matters because a zone that
    read nothing produces no entry in `results`, and scoring the ratio over only what came
    back would let a document that failed two of three zones pass on the strength of the one
    that happened to work.
    """
    basis = set(expected_fields) if expected_fields is not None else set(results)
    checkable = {n for n in basis if n in FIELD_PATTERNS}
    if checkable:
        good = sum(1 for n in checkable
                   if n in results and is_trustworthy_unattended(
                       n, results[n]["value"], results[n]["confidence"], results[n]["engine"]))
        if good / len(checkable) < LAYOUT_MATCH_MIN_RATIO:
            return {}, (f"layout mismatch: only {good}/{len(checkable)} shape-checked zones "
                        f"produced a well-formed value")

    kept = {n: r for n, r in results.items()
            if is_trustworthy_unattended(n, r["value"], r["confidence"], r["engine"])}
    return kept, "" if kept else "no zone produced a trustworthy value"


def needs_fallback(field_name: str, text: str, confidence: float, word_count: int) -> bool:
    """Decide whether the vision model should get a second look at this tile."""
    text = (text or "").strip()
    if word_count == 0 or not text:
        return True
    if confidence < TESSERACT_MIN_CONFIDENCE:
        return True
    if len(text) < 2:
        return True

    alnum = sum(c.isalnum() for c in text)
    if alnum / len(text) < 0.5:
        return True

    # The strongest signal available: a container number that does not look like a container
    # number is wrong no matter how confident Tesseract was about the characters.
    pattern = FIELD_PATTERNS.get(field_name)
    if pattern and not pattern.search(text.upper()):
        return True

    return False


def vision_llm_region(crop, field_name: str) -> tuple[str, float]:
    """Ask the local vision model to read the tile.

    Qwen3.5 is a reasoning model: without enable_thinking=false the entire token budget is
    spent in reasoning_content and `content` comes back empty.

    Never raises. If Lemonade is busy, cold, or down, the caller keeps the Tesseract answer.
    """
    import base64
    import httpx

    buf = io.BytesIO()
    crop.convert("RGB").save(buf, format="JPEG", quality=95)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    label = FIELD_LABELS.get(field_name, field_name.replace("_", " "))
    prompt = (
        f"This is a cropped region of a shipping document. It contains the {label}. "
        "Reply with ONLY the exact characters visible, no explanation and no added "
        "punctuation. If nothing is readable reply NONE."
    )

    try:
        resp = httpx.post(
            f"{LEMONADE_API_BASE}/chat/completions",
            timeout=20.0,
            json={
                "model": LEMONADE_VISION_MODEL,
                "temperature": 0,
                "max_tokens": 48,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }],
            },
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"].get("content") or ""
    except Exception as exc:
        logger.warning("vision fallback unavailable for %s: %s", field_name, exc)
        return "", 0.0

    text = content.strip().splitlines()[0].strip() if content.strip() else ""
    text = text.strip().strip('"').rstrip(".")
    if not text or text.upper() == "NONE":
        return "", 0.0

    pattern = FIELD_PATTERNS.get(field_name)
    confidence = 0.90 if (pattern and pattern.search(text.upper())) else 0.75
    return text, confidence


# A SCAC is a 2-4 letter carrier code. On these documents it is usually printed right next to
# the carrier's name - "BEST BAY TRUCKING INC SCAC: BBYG" - or on the line under it, so a box
# drawn round the carrier block catches both. Each field takes its own half.
_SCAC_LABELLED = re.compile(
    r"\b(?:truck|dray|ssl|carrier|motor)?\s*scac\s*[:.\-]?\s*([A-Z]{2,4})\b", re.I)
_SCAC_LABEL_BLOCK = re.compile(
    r"\b(?:truck|dray|ssl|carrier|motor)?\s*scac\s*[:.\-]?\s*[A-Z]{2,4}\b", re.I)
# Trailing junk that shares the line with the carrier block on some terminal forms.
_AFTER_COMPANY = re.compile(
    r"\b(?:truck\s*(?:plt|plate)|trailer|chassis\s*id|plt)\b.*$", re.I)
_COMPANY_LABEL = re.compile(r"^\s*(?:del/rec\s*)?(?:carrier|company|motor\s*carrier|trucker)\s*[:.\-]\s*", re.I)
_COMPANY_SUFFIX_NOISE = re.compile(r"[\s,;:._\-]+$")


def _lone_code_line(line: str) -> bool:
    """A line holding nothing but a 2-4 letter token, which is how a bare SCAC is printed."""
    t = line.strip().strip(":.-,")
    return bool(t) and t.isalpha() and 2 <= len(t) <= 4


def extract_scac(text: str) -> str:
    """Pull the carrier code out of a crop that may also hold the carrier's name.

    Only two things are treated as a code: an explicitly labelled one, and a line containing
    nothing else. Guessing by shape does not work here - carrier names are printed in capitals
    and full of short words, so LAND, BEST and BAY are indistinguishable from a real code.
    Returning nothing is better than returning a word out of the company's name.
    """
    if not text:
        return ""
    m = _SCAC_LABELLED.search(text)
    if m:
        return m.group(1).upper()
    for line in text.splitlines():
        if _lone_code_line(line):
            return line.strip().strip(":.-,").upper()
    return ""


def extract_company(text: str) -> str:
    """Pull the carrier's name out of the same crop, without the code.

    A box drawn round the carrier block often spans two lines - the name on one, the code on
    the other - so whole lines are dropped rather than tokens. Nothing is ever removed from
    inside a line, which is what previously turned "LAND AIR SEA IMPORT EXPORT" into
    "AIR SEA IMPORT EXPORT".
    """
    if not text:
        return ""
    # Drop the labelled construct, label and code together, before looking at lines.
    cleaned = _SCAC_LABEL_BLOCK.sub(" ", text)

    kept = [ln for ln in cleaned.splitlines() if ln.strip() and not _lone_code_line(ln)]
    s = " ".join(kept) if kept else ""

    s = _AFTER_COMPANY.sub(" ", s)
    s = _COMPANY_LABEL.sub("", s.strip())
    s = re.sub(r"\s+", " ", s).strip()
    return _COMPANY_SUFFIX_NOISE.sub("", s).strip()


def normalize_value(field_name: str, text: str) -> str:
    """Tidy a raw reading into something worth putting in the form."""
    value = re.sub(r"\s+", " ", (text or "").strip())
    if not value:
        return ""

    # Crops often catch the printed caption alongside the value.
    value = re.sub(r"^[A-Za-z ./#]{2,24}\s*[:#]\s*", "", value).strip()
    # And when the caption sits just outside the box, its separator is still inside it.
    value = value.lstrip(":#|-–— \t").rstrip(":#|,; \t")

    if field_name == "scac":
        return extract_scac(text)
    if field_name == "company":
        return extract_company(text)

    if field_name in ("container_number", "chassis_number", "seal_number"):
        value = value.upper().replace(" ", "").replace("-", "")
        value = _fix_iso6346(field_name, value)

    if field_name in TIME_FIELDS:
        value = fix_clock_time(value)

    # A zone is a rectangle, so it catches whatever else falls inside it - a trailing size
    # code, the edge of the next character. Where the field has one exact shape, keep only
    # that: "TCLU5341610F" is the right container number with a stray F attached.
    exact = FIELD_PATTERNS.get(field_name) if field_name in _EXACT_SHAPE_FIELDS else None
    if exact:
        m = exact.search(value.upper())
        if m:
            value = m.group(0)

    return value


TIME_FIELDS = frozenset({"time", "appointment_time", "gate_in", "gate_out"})
_CLOCK = re.compile(r"^([0-9OoSsIlBZ]{1,2})\s*[:.;,]\s*([0-9OoSsIlBZ]{2})\s*([ap])?\.?\s*(m)?\.?$",
                    re.I)
_CLOCK_DIGITS = str.maketrans("OoSsIlBZ", "00511182")


def fix_clock_time(value: str) -> str:
    """Repair a handwritten time of day: "S:15am" -> "5:15am", "5.28am" -> "5:28am".

    Only a value that is nothing but a time is touched, and only when the repair gives a
    real time. A terminal's "Mar/18/26 07:51:12" gate stamp is left exactly as read.
    """
    m = _CLOCK.match((value or "").strip())
    if not m:
        return value
    hour = int(m.group(1).translate(_CLOCK_DIGITS))
    minute = int(m.group(2).translate(_CLOCK_DIGITS))
    meridiem = (m.group(3) or "").lower()
    if minute > 59 or hour > (12 if meridiem else 23) or (meridiem and hour == 0):
        return value
    return f"{hour:0{len(m.group(1))}d}:{minute:02d}{meridiem + 'm' if meridiem else ''}"


def _fix_iso6346(field_name: str, value: str) -> str:
    """Repair the classic OCR confusions in a container/chassis number.

    Only applied when it actually turns a non-matching string into a matching one, so a
    genuinely odd value is never mangled into a plausible-looking wrong one.
    """
    pattern = FIELD_PATTERNS.get(field_name)
    if not pattern or pattern.search(value) or len(value) < 11:
        return value

    letters = {"0": "O", "1": "I", "5": "S", "8": "B"}
    digits = {"O": "0", "Q": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2"}

    head = "".join(letters.get(c, c) for c in value[:4])
    tail = "".join(digits.get(c, c) for c in value[4:11])
    candidate = head + tail + value[11:]

    return candidate if pattern.search(candidate) else value


def _psm_for(field_name: str) -> int:
    # Everything except free-text notes is a single line; PSM 3 (the Tesseract default) tries
    # to find a page layout inside a 40-pixel strip and does badly.
    return 6 if field_name == "notes" else 7


def rapidocr_region(crop) -> tuple:
    """Read a crop with RapidOCR, recognition only.

    Measured against filenames as ground truth, this reads a cropped field correctly 82.5%
    of the time against tesseract's 70%, at roughly a tenth of the time per crop. Detection
    is skipped because a crop is already one line - left on, the detector hunts for text
    regions inside a strip barely taller than the characters and often finds none.

    Returns ("", 0.0) on any problem so the caller simply keeps the tesseract reading.
    """
    try:
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
        global _RAPIDOCR
        if _RAPIDOCR is None:
            _RAPIDOCR = RapidOCR()
        res, _ = _RAPIDOCR(np.array(crop.convert("RGB")),
                           use_det=False, use_cls=False, use_rec=True)
        if not res:
            return "", 0.0
        text = " ".join(r[0] if isinstance(r, (list, tuple)) else str(r) for r in res)
        scores = [float(r[1]) for r in res
                  if isinstance(r, (list, tuple)) and len(r) > 1 and
                  isinstance(r[1], (int, float))]
        return text.strip(), (sum(scores) / len(scores) if scores else 0.80)
    except Exception as exc:
        logger.debug("rapidocr unavailable: %s", exc)
        return "", 0.0


_RAPIDOCR = None


def _read_tile(img, rect: dict, field_name: str, allow_llm: bool) -> dict:
    crop, box = crop_normalized(img, rect)
    prepared = upscale_for_ocr(crop)

    text, conf, words = tesseract_region(prepared, _psm_for(field_name))
    engine = "tesseract"

    # Prefer RapidOCR when tesseract's answer does not have the shape the field wants, or it
    # read nothing. It is markedly better on small crops, which is all this path ever sees.
    if needs_fallback(field_name, text, conf, words):
        r_text, r_conf = rapidocr_region(crop)
        if r_text:
            pat = FIELD_PATTERNS.get(field_name)
            r_ok = bool(pat.search(normalize_value(field_name, r_text).upper())) if pat else True
            t_ok = bool(pat.search((text or "").upper())) if pat else False
            if r_ok and not t_ok:
                text, conf, words, engine = r_text, max(r_conf, 0.80), 1, "rapidocr"

    if allow_llm and needs_fallback(field_name, text, conf, words):
        llm_text, llm_conf = vision_llm_region(crop, field_name)
        if llm_text:
            text, conf, engine = llm_text, llm_conf, "vision_llm"
        else:
            engine = "tesseract_low"
    elif not allow_llm and needs_fallback(field_name, text, conf, words):
        engine = "tesseract_low"

    value = normalize_value(field_name, text)
    if not value:
        engine = "none"
        conf = 0.0

    return {
        "field_name": field_name,
        "value": value,
        "raw_text": text,
        "confidence": round(conf, 4),
        "engine": engine,
        "rect": rect,
        "crop_px": {"x0": box[0], "y0": box[1], "x1": box[2], "y1": box[3]},
    }


def ocr_region(job_id: str, field_name: str, rect: dict, page_number: int = 1,
               allow_llm: bool = True) -> dict:
    """Read a single rectangle of one document."""
    validate_field_name(field_name)
    rect = validate_rect(rect)
    img = render_page(resolve_document_path(job_id), page_number)
    result = _read_tile(img, rect, field_name, allow_llm)
    result["page_number"] = page_number
    result["page_width_pt"] = img.width / (RENDER_DPI / 72.0)
    result["page_height_pt"] = img.height / (RENDER_DPI / 72.0)
    return result


def ocr_regions(job_id: str, rects: dict, page_number: int = 1,
                llm_budget: int = DEFAULT_LLM_BUDGET) -> dict:
    """Read several rectangles of one document in a single page render.

    Tesseract runs for every field first, then the vision model is offered only to the worst
    offenders. Lemonade keeps one model loaded, so vision calls serialize; without a budget a
    document type with six stale templates would take twenty seconds to open.
    """
    img = render_page(resolve_document_path(job_id), page_number)

    results: dict[str, dict] = {}
    for field_name, rect in rects.items():
        validate_field_name(field_name)
        try:
            results[field_name] = _read_tile(img, validate_rect(rect), field_name,
                                             allow_llm=False)
        except ZoneError as exc:
            logger.warning("skipping zone %s on %s: %s", field_name, job_id, exc)

    if llm_budget > 0:
        weak = [name for name, r in results.items() if r["engine"] in ("tesseract_low", "none")]
        # Weakest first, so a limited budget is spent where it can help most.
        weak.sort(key=lambda n: results[n]["confidence"])
        for field_name in weak[:llm_budget]:
            crop, _ = crop_normalized(img, results[field_name]["rect"])
            text, conf = vision_llm_region(crop, field_name)
            value = normalize_value(field_name, text)
            if value:
                results[field_name].update(
                    value=value, raw_text=text, confidence=round(conf, 4), engine="vision_llm"
                )

    for r in results.values():
        r["page_number"] = page_number

    return results


# --------------------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------------------

def get_conn():
    """A plain psycopg2 connection.

    Not shared.db_client: TableQuery interpolates values into SQL as strings, and this module
    handles user-supplied field names. Not shared.auth.get_db either, since importing that
    module pulls in bcrypt/passlib, which the ocr_api image does not have.
    """
    import psycopg2

    return psycopg2.connect(DATABASE_URL)


def tenant_for_job(conn, job_id: str) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT tenant_id FROM ocr_documents WHERE job_id = %s", (job_id,))
        row = cur.fetchone()
    return str(row[0]) if row and row[0] else DEFAULT_TENANT_ID


def document_type_for_job(conn, job_id: str) -> Optional[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT document_type FROM ocr_documents WHERE job_id = %s", (job_id,))
        row = cur.fetchone()
    return row[0] if row else None


def location_for_job(conn, job_id: str) -> Optional[str]:
    """The issuer recorded for a document, which is what its zone template is keyed on."""
    with conn.cursor() as cur:
        cur.execute("SELECT location FROM ocr_documents WHERE job_id = %s", (job_id,))
        row = cur.fetchone()
    return row[0] if row else None


def load_templates(conn, tenant_id: str, location: str, page_number: int = 1) -> dict:
    """Zone templates for one issuer's layout, as {field_name: {x, y, w, h, ...}}."""
    location = validate_location(location)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT field_name, x, y, w, h, sample_count, updated_at
              FROM ocr_zone_templates
             WHERE tenant_id = %s AND location = %s AND page_number = %s
             ORDER BY field_name
            """,
            (tenant_id, location, page_number),
        )
        rows = cur.fetchall()

    return {
        r[0]: {
            "x": r[1], "y": r[2], "w": r[3], "h": r[4],
            "sample_count": r[5],
            "updated_at": r[6].isoformat() if r[6] else None,
        }
        for r in rows
    }


# How many recent samples the template is derived from. Long enough to be stable against one
# careless drag, short enough that a genuine form redesign works its way in.
TEMPLATE_WINDOW = 20
# Templates are grown past the drawn median on purpose. A box that is slightly too big picks
# up a neighbouring word, which the field pattern usually rejects; a box that is slightly too
# small truncates the value silently, and nothing downstream can tell.
TEMPLATE_GROW = 1.15


def recompute_template(conn, tenant_id: str, location: str, field_name: str,
                       page_number: int = 1,
                       page_size_pt: Optional[tuple] = None) -> Optional[dict]:
    """Rebuild one template from its sample log.

    The template table is a cache, never authoritative state: recomputing from scratch means
    a change to this rule can be replayed over the whole corpus, which an incrementally
    updated average could never be.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH recent AS (
                SELECT x, y, w, h
                  FROM ocr_zone_samples
                 WHERE tenant_id = %s AND location = %s AND field_name = %s
                   AND page_number = %s AND deleted_at IS NULL
                 ORDER BY created_at DESC
                 LIMIT %s
            )
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY x + w / 2.0),
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY y + h / 2.0),
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY w),
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY h),
                   max(w), max(h), count(*)
              FROM recent
            """,
            (tenant_id, location, field_name, page_number, TEMPLATE_WINDOW),
        )
        cx, cy, pw, ph, mw, mh, n = cur.fetchone()

        if not n:
            cur.execute(
                """
                DELETE FROM ocr_zone_templates
                 WHERE tenant_id = %s AND location = %s
                   AND field_name = %s AND page_number = %s
                """,
                (tenant_id, location, field_name, page_number),
            )
            return None

        # Below a handful of samples the percentile is meaningless, so take the widest seen.
        w = float(mw if n < 5 else pw) * TEMPLATE_GROW
        h = float(mh if n < 5 else ph) * TEMPLATE_GROW
        x = min(max(float(cx) - w / 2.0, 0.0), 1.0)
        y = min(max(float(cy) - h / 2.0, 0.0), 1.0)
        w = min(w, 1.0 - x)
        h = min(h, 1.0 - y)

        page_w, page_h = page_size_pt if page_size_pt else (None, None)
        cur.execute(
            """
            INSERT INTO ocr_zone_templates
                   (tenant_id, location, field_name, page_number,
                    x, y, w, h, page_width_pt, page_height_pt, sample_count, origin)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'drawn')
            ON CONFLICT (tenant_id, location, field_name, page_number)
            DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y,
                          w = EXCLUDED.w, h = EXCLUDED.h,
                          sample_count = EXCLUDED.sample_count,
                          page_width_pt  = COALESCE(EXCLUDED.page_width_pt,
                                                    ocr_zone_templates.page_width_pt),
                          page_height_pt = COALESCE(EXCLUDED.page_height_pt,
                                                    ocr_zone_templates.page_height_pt),
                          origin = 'drawn'
            """,
            (tenant_id, location, field_name, page_number,
             x, y, w, h, page_w, page_h, n),
        )

    return {"x": x, "y": y, "w": w, "h": h, "sample_count": n}


def record_sample(conn, tenant_id: str, location: str, field_name: str, job_id: str,
                  rect: dict, page_number: int = 1, ocr_text: Optional[str] = None,
                  engine: Optional[str] = None,
                  confidence: Optional[float] = None) -> str:
    """Log one human-drawn rectangle. Only ever called for boxes a person actually dragged."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ocr_zone_samples
                   (tenant_id, location, field_name, page_number, job_id,
                    x, y, w, h, ocr_text, engine, confidence, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'user_draw')
            RETURNING id
            """,
            (tenant_id, location, field_name, page_number, job_id,
             rect["x"], rect["y"], rect["w"], rect["h"], ocr_text, engine, confidence),
        )
        return str(cur.fetchone()[0])


def merge_zone_fields(extracted_fields: list, job_id: str, location: Optional[str],
                      file_path: Optional[str] = None) -> list:
    """Ingest hook: overlay zone readings on the regex extractor's output.

    Called from worker/tasks.py once the document has been classified. Zone values win for
    fields they cover, because a rectangle a human placed on this exact layout beats a regex
    sweeping the whole page; regex-only fields are left untouched.

    Never raises - a zone problem must not fail an otherwise good OCR job.
    """
    try:
        location = validate_location(location)
    except ZoneError:
        return extracted_fields

    try:
        conn = get_conn()
    except Exception as exc:
        logger.warning("zone merge skipped for %s: no database (%s)", job_id, exc)
        return extracted_fields

    try:
        tenant_id = tenant_for_job(conn, job_id)
        templates = load_templates(conn, tenant_id, location)
        if not templates:
            return extracted_fields

        rects = {name: {k: t[k] for k in ("x", "y", "w", "h")}
                 for name, t in templates.items()}
        # Vision is left on here: ingest is not blocking a human, and it runs once per doc.
        results = ocr_regions(job_id, rects, page_number=1)
    except Exception as exc:
        logger.warning("zone merge failed for %s: %s", job_id, exc)
        return extracted_fields
    finally:
        conn.close()

    # Nobody is watching an ingest, and a zone value replaces whatever the extractor found,
    # so a wrong one is worse than none, even keyed on the issuer.
    results, dropped_reason = filter_trustworthy(results, expected_fields=templates.keys())
    if dropped_reason:
        logger.info("zone merge skipped for %s (%s): %s", job_id, location, dropped_reason)
        return extracted_fields

    merged = {f["name"]: f for f in extracted_fields}
    for field_name, r in results.items():
        if not r["value"]:
            continue
        merged[field_name] = {
            "name": field_name,
            "value": r["value"],
            "confidence": r["confidence"],
            "page": r.get("page_number", 1),
            "bbox": {**r["rect"], "unit": "page_fraction",
                     "source": "zone_template", "engine": r["engine"]},
        }

    return list(merged.values())
