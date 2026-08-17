#!/usr/bin/env python3
"""Self-check for the zone OCR trustworthiness gate.

This gate decides whether a zone reading is safe to write with nobody looking at it - at
ingest and during backfill. It got this job after a first pass wrote 291 junk fields across
115 documents: the `container_eir_in` template was applied to documents that share the
document_type but not the layout, and a plain confidence floor could not catch it, because
the vision model reports a flat 0.75 for anything it manages to read.

Run inside the container so it sees the same code the pipeline does:
    docker exec -i tms-ocr-api python /app/../scripts/test_zone_gate.py
    docker cp scripts/test_zone_gate.py tms-ocr-api:/tmp/ && \
      docker exec tms-ocr-api python /tmp/test_zone_gate.py
"""
import sys

sys.path.insert(0, "/app")

from shared.zone_ocr import filter_trustworthy, is_trustworthy_unattended  # noqa: E402

FIELD_CASES = [
    # (field, value, confidence, engine, should_keep, why)
    ("chassis_number", "AIMZ401646", 0.90, "vision_llm", True, "the real thing"),
    ("chassis_number", "IHAL", 0.23, "tesseract_low", False, "too short, wrong shape"),
    ("chassis_number", "(110V)LANDAIRS", 0.75, "vision_llm", False, "not a chassis number"),
    ("chassis_number", "72200", 0.75, "vision_llm", False, "digits only"),
    ("chassis_number", "E_NOT_TE_RECHED", 0.75, "vision_llm", False, "OCR noise"),
    # Repetition runaway: satisfies [A-Z]{4}\d{7} by accident, caught on length.
    ("chassis_number", "IOOO" + "0" * 44, 0.75, "vision_llm", False, "model degeneration"),
    ("date", "06-Jan-2026", 0.75, "vision_llm", True, "terminals print DD-Mon-YYYY"),
    ("date", "01/06/2026", 0.75, "vision_llm", True, "numeric form"),
    ("date", "2026-01-06", 0.75, "vision_llm", True, "ISO form"),
    ("date", "4002", 0.75, "vision_llm", False, "not a date"),
    ("date", "POTS", 0.29, "tesseract_low", False, "OCR noise"),
    ("date", "ECTION", 0.75, "vision_llm", False, "fragment of a word"),
    ("time", "11:27:49", 0.90, "vision_llm", True, "well formed"),
    ("time", "NOT MET BEFORE", 0.75, "vision_llm", False, "prose"),
    # No pattern to check against, so a confident tesseract read is the bar; an unverifiable
    # vision read of free text is not good enough to write unattended.
    ("terminal", "APM TERMINALS", 0.945, "tesseract", True, "confident tesseract"),
    ("terminal", "APM TERMINALS", 0.75, "vision_llm", False, "no shape check possible"),
    ("terminal", "", 0.9, "tesseract", False, "empty"),
]

TEMPLATE_FIELDS = ["chassis_number", "date", "time"]

DOC_CASES = [
    (
        "template fits the layout",
        {
            "chassis_number": {"value": "AIMZ401646", "confidence": 0.90, "engine": "vision_llm"},
            "date": {"value": "06-Jan-2026", "confidence": 0.75, "engine": "vision_llm"},
            "time": {"value": "11:27:49", "confidence": 0.90, "engine": "vision_llm"},
        },
        ["chassis_number", "date", "time"],
    ),
    (
        "different layout, same document_type",
        {
            "chassis_number": {"value": "E_NOT_TE_RECHED", "confidence": 0.75, "engine": "vision_llm"},
            "date": {"value": "ECTION", "confidence": 0.75, "engine": "vision_llm"},
            "time": {"value": "10:00", "confidence": 0.90, "engine": "vision_llm"},
        },
        [],  # the lone well-formed time is coincidence, so the whole pass goes
    ),
    (
        "only one zone returned anything",
        # The other two produced no row at all. Scoring the ratio over just what came back
        # would pass this on 1/1; it has to be judged against the full template.
        {"time": {"value": "10:00", "confidence": 0.90, "engine": "vision_llm"}},
        [],
    ),
]


def main() -> int:
    failures = 0

    print("per-field gate")
    for field, value, conf, engine, expected, why in FIELD_CASES:
        got = is_trustworthy_unattended(field, value, conf, engine)
        ok = got == expected
        failures += not ok
        shown = value if len(value) <= 24 else value[:21] + "..."
        print(f"  {'ok  ' if ok else 'FAIL'} {'KEEP' if got else 'DROP'} "
              f"{field:<15} {shown!r:<26} {why}")

    print("\nwhole-document gate")
    for label, results, expected_kept in DOC_CASES:
        kept, reason = filter_trustworthy(results, expected_fields=TEMPLATE_FIELDS)
        ok = sorted(kept) == sorted(expected_kept)
        failures += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {label:<38} kept={sorted(kept)} {reason}")

    print()
    if failures:
        print(f"FAILED: {failures} case(s)")
        return 1
    print(f"all {len(FIELD_CASES) + len(DOC_CASES)} cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
