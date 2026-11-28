#!/usr/bin/env python3
"""Bootstrap the document classifier from signals already present in the corpus.

There are no human labels yet - nothing has ever been marked verified - so the nearest
neighbour classifier has nothing to compare against. These seeds get it off the ground.

Everything here is chosen for precision over coverage. A wrong seed teaches the classifier
something false, and it will repeat that confidently forever, so a document is only labelled
on an axis when the evidence is unambiguous:

  location    exactly one issuer marker appears in the text. Documents mentioning two
              terminals (a transfer, or a form quoting another yard) are skipped. LASIE is
              the issuer only of a page carrying its POD header (form_signature): every
              terminal prints "LASIE LOGISTICS" as the trucker, and treating that as an
              issuer marker once labelled ITS gate tickets as LASIE forms.
  direction   the filename states EIR IN / EIR OUT, or the text has an unambiguous
              IN GATE / OUT GATE. Filenames like Receipt_20260130_0002.pdf are scanner
              batch names carrying no type information and are ignored entirely.
  load_state  the text says empty or full, but not both.
  equipment   a chassis number is present without a container number, or vice versa.
  doc_class   the LASIE POD header, or where direction or an explicit POD/invoice
              filename settles it.

Seeds are written with source='seed' and are outvoted by any human label on the same
document. Re-running replaces the previous seeds rather than stacking duplicates.

    docker exec -i tms-ocr-api python /tmp/seed_classification_labels.py [--dry-run]
"""
import os
import re
import sys

sys.path.insert(0, "/app")

from shared.doc_classifier import form_signature  # noqa: E402
from shared.zone_ocr import DEFAULT_TENANT_ID, get_conn  # noqa: E402

ISSUERS = {
    "flexivan":        r"flexi ?van",
    "total_terminals": r"total terminals international|\btti\b",
    "apm":             r"apm terminal",
    "yusen":           r"yusen",
    "fenix":           r"fenix marine",
    "wbct":            r"west basin container|\bwbct\b",
    "everport":        r"everport",
    "trapac":          r"tra ?pac",
    "pct":             r"pacific container terminal",
    "lbct":            r"long beach container terminal",
    "matson":          r"matson",
    "its":             r"international\s+transportation\s+serv",
}

# Scanner default names. "Receipt_20260130_0002.pdf" is a FlexiVan EIR as often as a receipt,
# so the word in the filename means nothing. The scanner's presets also produce Invoice_ and
# Document_ names; treating "Invoice_" as meaningful labelled 174 LASIE PODs as invoices.
SCANNER_NAME = re.compile(r"^(receipt|bill|invoice|document|scan|img|doc)[_-]?\d{6,}", re.I)

CONTAINER_RE = re.compile(r"\b[A-Z]{4}\d{7}\b")
CHASSIS_WORD = re.compile(r"chassis", re.I)


def classify_seed(filename: str, text: str) -> dict:
    fn = (filename or "")
    low = (text or "").lower()
    semantic_name = not SCANNER_NAME.match(fn)
    out = {}

    signature = form_signature(text)
    matched = [name for name, pat in ISSUERS.items() if re.search(pat, low)]
    if signature:
        out["location"] = signature["location"]
    elif len(matched) == 1:
        out["location"] = matched[0]

    if semantic_name and re.search(r"eir *out", fn, re.I):
        out["direction"] = "out"
    elif semantic_name and re.search(r"eir *in", fn, re.I):
        out["direction"] = "in"
    else:
        out_gate = re.search(r"out ?gate|gate ?out", low)
        in_gate = re.search(r"in ?gate|gate ?in", low)
        if out_gate and not in_gate:
            out["direction"] = "out"
        elif in_gate and not out_gate:
            out["direction"] = "in"

    empty = re.search(r"\bempty\b|\bmty\b", low)
    full = re.search(r"\bfull\b|\bloaded\b|load ?out", low)
    if empty and not full:
        out["load_state"] = "empty"
    elif full and not empty:
        out["load_state"] = "full"

    has_container = bool(CONTAINER_RE.search(text or ""))
    has_chassis = bool(CHASSIS_WORD.search(text or ""))
    if has_chassis and not has_container:
        out["equipment"] = "chassis"
    elif has_container and not has_chassis:
        out["equipment"] = "container"

    if signature:
        out["doc_class"] = signature["doc_class"]
        out.pop("direction", None)
    elif out.get("direction") or re.search(r"\beir\b", fn, re.I):
        out["doc_class"] = "eir"
    elif semantic_name and re.search(r"\bpod\b|proof of delivery", fn, re.I):
        out["doc_class"] = "pod"
    elif semantic_name and re.search(r"invoice", fn, re.I):
        out["doc_class"] = "invoice"
    elif semantic_name and re.search(r"\btax\b", fn, re.I):
        out["doc_class"] = "business_other"

    return out


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT job_id, filename, ocr_text FROM ocr_documents
         WHERE ocr_text IS NOT NULL AND length(ocr_text) >= 40
    """)
    rows = cur.fetchall()

    seeds, axis_counts = [], {}
    for job_id, filename, text in rows:
        labels = classify_seed(filename, text)
        if not labels:
            continue
        seeds.append((job_id, labels))
        for a in labels:
            axis_counts[a] = axis_counts.get(a, 0) + 1

    print(f"documents scanned : {len(rows)}")
    print(f"documents seeded  : {len(seeds)}")
    for axis, n in sorted(axis_counts.items(), key=lambda kv: -kv[1]):
        print(f"  {axis:<12} {n:>5}")

    if dry:
        print("\n(dry run - nothing written)")
        conn.close()
        return 0

    cur.execute("DELETE FROM ocr_classification_labels WHERE source = 'seed'")
    print(f"\ncleared previous seeds: {cur.rowcount}")

    for job_id, labels in seeds:
        cur.execute("""
            INSERT INTO ocr_classification_labels
                   (tenant_id, job_id, location, equipment, direction,
                    load_state, doc_class, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'seed')
        """, (DEFAULT_TENANT_ID, job_id, labels.get("location"), labels.get("equipment"),
              labels.get("direction"), labels.get("load_state"), labels.get("doc_class")))

    conn.commit()
    print(f"seeds written: {len(seeds)}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
