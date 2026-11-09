"""Find field values on the page and record where they were found.

The extractor ran regex over the flattened OCR text. That finds a value and throws away its
position, which is why ocr_extracted_fields.bbox was empty on every one of 2556 rows.

Tesseract already reports a box for every word it reads. Working from those positioned words
instead of a flat string means detecting a value and knowing where it sits are the same
operation - no second pass, no searching for the text again afterwards.

Two ways a value gets found:

  pattern   the value has a recognisable shape and needs no context. A container number is
            four letters and seven digits wherever it appears.
  label     the value is only identifiable by the caption printed next to it. "Terminal" and
            "Seal" mean nothing as shapes, so the label is located and the value read from
            beside it, or from the line beneath when the caption sits above its box.

Everything produced here is a proposal. Agreement across many documents of one layout is what
turns a proposal into a zone template, and a human is what turns it into a source of truth.
"""
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# Captions to look for, per field. Matched case-insensitively against the words on a line.
# Order matters only in that the first match on a page wins.
FIELD_LABELS_ON_PAGE = {
    "container_number":  ["container #", "container no", "container number", "container", "unit #", "equip #"],
    "chassis_number":    ["chassis id", "chassis no", "chassis #", "chassis number", "chassis"],
    "seal_number":       ["seal #", "seal no", "seal number", "seal"],
    "terminal":          ["terminal", "location", "yard", "depot"],
    "vessel_voyage":     ["vessel", "voyage", "vessel/voyage", "vsl"],
    "steamship_line":    ["steamship line", "steamship", "shipping line", "ocean carrier", "ssl"],
    "scac":              ["scac", "truck scac", "dray scac", "carrier scac"],
    "company":           ["carrier", "company", "motor carrier", "trucker", "del/rec"],
    "driver_name":       ["driver", "driver name", "drivers name"],
    "license_plate":     ["license plate", "license no", "license #", "lic plate", "lic #",
                          "truck plate", "truck plt", "plate no", "plate #", "plate"],
    "transaction_type":  ["transaction type", "trans type", "txn type", "move type",
                          "movement type", "movement"],
    "container_size":    ["container size", "size/type", "size type", "iso type",
                          "iso code", "sz/tp", "size"],
    "reference_number":  ["reference", "ref #", "ref no", "reference no", "bol"],
    "booking_number":    ["booking/bl", "booking/bol", "booking #", "booking no",
                          "booking number", "booking", "bkg #", "bkg"],
    "invoice_number":    ["invoice #", "invoice no", "invoice number", "inv #"],
    "receipt_number":    ["receipt #", "receipt no", "ticket #", "tic #", "transaction"],
    "load_number":       ["load #", "load no", "load number"],
    "weight":            ["weight", "gross wt", "gross weight", "tare", "net wt"],
    "amount":            ["amount", "total", "amount due", "total due"],
    "rate":              ["rate"],
    "appointment_date":  ["appointment date", "appt date"],
    "appointment_time":  ["appointment time", "appt time"],
    "gate_in":           ["in gate", "gate in", "time in"],
    "gate_out":          ["out gate", "gate out", "time out"],
    "yard_location":     ["yard location", "yard loc", "position", "slot"],
    "pickup_location":   ["pickup", "pick up", "origin"],
    "delivery_location": ["delivery", "deliver to", "destination", "consignee"],
    "fuel_type":         ["fuel", "fuel type", "product"],
    "date":              ["date"],
    "time":              ["time"],
}

# Some captions are the tail of a longer one. "carrier" ends "ocean carrier", which names
# the steamship line rather than the trucker hauling the box, so the line belongs to the
# more specific caption and the general one has to let it go.
CAPTION_YIELDS_TO = {"company": "steamship_line",
                     "receipt_number": "transaction_type"}

# Terminals and chassis providers. Finding one of these names is the single most reliable
# thing on the page - it identifies both the issuer and, with it, the layout.
ISSUER_NAMES = {
    "flexivan": r"flexi\s?van",
    "total_terminals": r"total\s+terminals",
    "apm": r"apm\s+terminals?",
    "yusen": r"yusen",
    "fenix": r"fenix",
    "wbct": r"west\s+basin|wbct",
    "everport": r"everport",
    "trapac": r"tra\s?pac",
    "pct": r"pacific\s+container",
    "lbct": r"long\s+beach\s+container",
    "matson": r"matson",
    "its": r"international\s+transportation",
}

# Values recognisable by shape alone, tried against individual words.
WORD_PATTERNS = {
    "container_number": re.compile(r"^[A-Z]{4}\d{7}$"),
    "chassis_number":   re.compile(r"^[A-Z]{4}\d{6,7}$"),
    "time":             re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$"),
    "date":             re.compile(r"^\d{1,4}[-/][A-Za-z0-9]{1,4}[-/]\d{2,4}$"),
    "amount":           re.compile(r"^\$?\d[\d,]*\.\d{2}$"),
}

# Words that are a caption rather than a value, so never returned as one.
_LABELISH = re.compile(
    r"^(no|number|#|:|date|time|name|id|to|from|the|of|and|in|out|total|amount)$", re.I)

MAX_LABEL_DISTANCE_PX = 420   # how far right of a caption its value may sit
MAX_VALUE_WORDS = 6

# Two floors, because the evidence is of two different kinds. A value that matches its
# field's expected shape is largely self-validating - a correctly read "06-Jan-2026" scores
# only 0.36 on a poor scan, and discarding it would throw away good data. A value with no
# shape to check has nothing behind it but the read itself, so it has to be a confident one.
MIN_CONFIDENCE_SHAPED = 0.30
MIN_CONFIDENCE_UNSHAPED = 0.60

# Printed terms and conditions, not data. The LASIE delivery receipt carries a paragraph
# containing CARRIER, CONSIGNEE and EQUIPMENT, so a caption search finds those words with
# high confidence and reads the surrounding legal text as a value.
BOILERPLATE = re.compile(
    r"must\s+unload|within\s+24\s+hours|failure\s+to\s+pay|billed\s+charges|"
    r"lien\s+on|per\s+diem|storage,?\s*rental|shall\s+be|hereby|terms\s+and\s+conditions|"
    r"assessed|thereafter|debris|subject\s+to", re.I)

# Stricter than the review page's versions. A gate event is a time, and "\d" alone let the
# heading "IN GATE" claim the transaction number printed under it.
GATE_PATTERN = re.compile(r"\d{1,2}:\d{2}|\d{1,4}[-/][A-Za-z0-9]{1,4}[-/]\d{2,4}")


# Every caption the detector knows about, as a flat set. A value that is itself a caption is
# a column header, not data - a header row reads as "CONTAINER # VESSEL VOYAGE", and looking
# right of "VESSEL" finds the word "VOYAGE" sitting where a value would be.
_ALL_CAPTIONS = None


def _all_captions() -> set:
    global _ALL_CAPTIONS
    if _ALL_CAPTIONS is None:
        _ALL_CAPTIONS = {a.lower().strip(" :.#") for al in FIELD_LABELS_ON_PAGE.values()
                         for a in al}
        _ALL_CAPTIONS |= {"no", "number", "id", "qty", "size", "type", "status", "description"}
    return _ALL_CAPTIONS


def _looks_like_data(field: str, value: str) -> bool:
    """Reject captions, column headers, legal boilerplate and smudge."""
    v = (value or "").strip()
    if len(v) < 2 or len(v) > 64:
        return False
    if BOILERPLATE.search(v):
        return False
    if v.lower().strip(" :.#") in _all_captions():
        return False
    alnum = sum(c.isalnum() for c in v)
    # Handwriting on a poor scan reads as a scatter of punctuation and stray letters. Real
    # values are mostly alphanumeric.
    if alnum < 2 or alnum / len(v) < 0.62:
        return False
    if len(v.split()) > MAX_VALUE_WORDS:
        return False
    return True


def _words_from(data: dict) -> list:
    """Flatten pytesseract's parallel arrays into word records with boxes."""
    out = []
    n = len(data.get("text", []))
    for i in range(n):
        text = (data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            continue
        if conf < 0:
            continue
        out.append({
            "text": text, "conf": conf / 100.0,
            "x": data["left"][i], "y": data["top"][i],
            "w": data["width"][i], "h": data["height"][i],
            "line": (data.get("block_num", [0] * n)[i],
                     data.get("par_num", [0] * n)[i],
                     data.get("line_num", [0] * n)[i]),
        })
    return out


def _lines_from(words: list) -> list:
    """Group words into lines, preserving reading order."""
    lines = {}
    for w in words:
        lines.setdefault(w["line"], []).append(w)
    out = []
    for key, ws in lines.items():
        ws.sort(key=lambda w: w["x"])
        out.append({
            "key": key, "words": ws,
            "text": " ".join(w["text"] for w in ws),
            "y": min(w["y"] for w in ws),
            "bottom": max(w["y"] + w["h"] for w in ws),
        })
    out.sort(key=lambda l: (l["y"], l["words"][0]["x"]))
    return out


def _box_of(words: list, W: int, H: int, pad: int = 3) -> dict:
    x0 = max(0, min(w["x"] for w in words) - pad)
    y0 = max(0, min(w["y"] for w in words) - pad)
    x1 = min(W, max(w["x"] + w["w"] for w in words) + pad)
    y1 = min(H, max(w["y"] + w["h"] for w in words) + pad)
    return {"x": x0 / W, "y": y0 / H, "w": (x1 - x0) / W, "h": (y1 - y0) / H}


def _clean_value(words: list) -> str:
    return re.sub(r"\s+", " ", " ".join(w["text"] for w in words)).strip(" :.-,;")


def _value_words_after_label(line: dict, label_end_idx: int) -> list:
    """The words to the right of a caption on the same line, up to the next caption."""
    ws = line["words"]
    if label_end_idx >= len(ws) - 1:
        return []
    anchor = ws[label_end_idx]
    picked = []
    for w in ws[label_end_idx + 1:]:
        if w["x"] - (anchor["x"] + anchor["w"]) > MAX_LABEL_DISTANCE_PX:
            break
        # A second caption on the same line ends this value ("SCAC: BBYG Truck Plt: 123").
        if picked and w["text"].endswith(":"):
            break
        if not picked and _LABELISH.match(w["text"].strip(":")):
            continue
        picked.append(w)
        if len(picked) >= MAX_VALUE_WORDS:
            break
    return picked


def _find_label(line: dict, aliases: list) -> Optional[int]:
    """Index of the last word of a caption on this line, if it is here."""
    low = [w["text"].lower().strip(":.#") for w in line["words"]]
    joined = " ".join(low)
    for alias in sorted(aliases, key=len, reverse=True):
        a = alias.lower().strip(":.#")
        if a not in joined:
            continue
        parts = a.split()
        for i in range(len(low) - len(parts) + 1):
            if low[i:i + len(parts)] == parts:
                return i + len(parts) - 1
    return None


def detect_fields(image, want: Optional[set] = None) -> dict:
    """Find every field we can on one page image.

    Returns {field_name: {value, rect, confidence, method}} with rects normalized 0..1.
    """
    import pytesseract
    from pytesseract import Output

    data = pytesseract.image_to_data(image, config="--psm 6 -l eng", output_type=Output.DICT)
    words = _words_from(data)
    if not words:
        return {}
    lines = _lines_from(words)
    W, H = image.width, image.height
    found = {}

    from shared.zone_ocr import FIELD_PATTERNS

    def offer(field, value, box_words, conf, method):
        if want and field not in want:
            return
        value = _clean_value(box_words) if value is None else value
        if not _looks_like_data(field, value):
            return

        pat = GATE_PATTERN if field in ("gate_in", "gate_out") else FIELD_PATTERNS.get(field)
        if pat:
            m = pat.search(value.upper())
            if not m:
                return
            # A caption match takes whole words, so "Container: CAAU9963680 40" arrives with
            # the size code attached. When the field has an exact shape, keep only that.
            if field in ("container_number", "chassis_number", "scac"):
                value = m.group(0)
            floor = MIN_CONFIDENCE_SHAPED
        else:
            floor = MIN_CONFIDENCE_UNSHAPED
        if conf < floor:
            return

        prev = found.get(field)
        if prev and prev["confidence"] >= conf:
            return
        found[field] = {"value": value, "rect": _box_of(box_words, W, H),
                        "confidence": round(conf, 3), "method": method}

    # 1. Shape alone. No caption needed, so these are the most dependable.
    for w in words:
        t = w["text"].strip(":.,")
        for field, pat in WORD_PATTERNS.items():
            if pat.match(t.upper() if field in ("container_number", "chassis_number") else t):
                offer(field, t.upper() if field.endswith("_number") else t,
                      [w], min(0.99, w["conf"] + 0.10), "pattern")

    # 2. The issuer's own name, which also identifies the layout.
    for line in lines:
        low = line["text"].lower()
        for issuer, pat in ISSUER_NAMES.items():
            m = re.search(pat, low)
            if not m:
                continue
            hit = [w for w in line["words"] if w["text"].lower() in m.group(0).split()] or line["words"]
            offer("terminal", _clean_value(hit), hit,
                  min(0.95, sum(w["conf"] for w in hit) / len(hit) + 0.15), "issuer")
            break

    # 3. Beside a caption, or beneath one when the caption sits above its box.
    for field, aliases in FIELD_LABELS_ON_PAGE.items():
        if want and field not in want:
            continue
        for idx, line in enumerate(lines):
            pos = _find_label(line, aliases)
            if pos is None:
                continue
            rival = CAPTION_YIELDS_TO.get(field)
            if rival and _find_label(line, FIELD_LABELS_ON_PAGE[rival]) is not None:
                continue
            vw = _value_words_after_label(line, pos)
            if not vw and idx + 1 < len(lines):
                # Caption above its value: take the line below, if it is close enough to
                # belong to the same box rather than being the next section.
                nxt = lines[idx + 1]
                if nxt["y"] - line["bottom"] < 2.2 * (line["bottom"] - line["y"]):
                    vw = [w for w in nxt["words"] if not _LABELISH.match(w["text"].strip(":"))]
                    vw = vw[:MAX_VALUE_WORDS]
            if vw:
                conf = sum(w["conf"] for w in vw) / len(vw)
                offer(field, None, vw, conf * 0.9, "label")
                break

    cn, ch = found.get("container_number"), found.get("chassis_number")
    if cn and ch and cn["value"] == ch["value"]:
        # Both patterns match four letters and seven digits, so one word satisfied each.
        found.pop("chassis_number")

    # SCAC and company share a crop on these forms, so reuse the same splitter the review
    # page uses rather than having two different ideas of where one ends.
    from shared.zone_ocr import normalize_value
    for field in ("scac", "company"):
        if field in found:
            v = normalize_value(field, found[field]["value"])
            if v:
                found[field]["value"] = v
            else:
                found.pop(field)

    return found
