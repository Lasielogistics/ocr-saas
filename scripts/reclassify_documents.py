#!/usr/bin/env python3
"""Re-run classification over every unreviewed document's stored text.

Run after the classifier's evidence changes - new seed labels, a new form signature - so the
review page stops showing the old answers. Only the classification columns and the derived
document_type are written: the text and fields are left alone, so this is safe to run while
a bulk OCR re-run is going. Verified or completed documents, and any a reviewer has
labelled, are skipped.

    docker cp scripts/reclassify_documents.py tms-ocr-worker:/tmp/
    docker exec tms-ocr-worker python /tmp/reclassify_documents.py [--dry-run]
"""
import collections
import sys

sys.path.insert(0, "/app")

from shared.doc_classifier import form_signature  # noqa: E402
from shared.zone_ocr import get_conn  # noqa: E402
from tasks import classify_text  # noqa: E402


def main() -> int:
    dry = "--dry-run" in sys.argv
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT d.id, d.job_id, d.ocr_text, d.document_type, d.location, d.doc_class
              FROM ocr_documents d
             WHERE d.status NOT IN ('verified', 'completed') AND d.completed_at IS NULL
               AND d.ocr_text IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM ocr_classification_labels l
                                WHERE l.job_id = d.job_id AND l.source = 'human'
                                  AND l.deleted_at IS NULL)
             ORDER BY d.job_id
        """)
        rows = cur.fetchall()

    moves = collections.Counter()
    for doc_id, job_id, text, old_type, old_loc, old_class in rows:
        classification, document_type = classify_text(job_id, text, old_type or "unknown")
        # lasie_form without the POD header came from the old seeds, which took "LASIE
        # LOGISTICS" printed as the trucker for the issuer. Where the classifier no longer
        # offers anything confident, a blank is more honest than that, and keeps LASIE zone
        # templates off a terminal's form.
        if old_loc == "lasie_form" and "location" not in classification \
                and not form_signature(text):
            classification.update(location=None, doc_class=None)
        new = (classification.get("location", old_loc), classification.get("doc_class", old_class))
        if new != (old_loc, old_class):
            moves[(f"{old_loc}/{old_class}", f"{new[0]}/{new[1]}")] += 1
        if dry:
            continue
        update = {"document_type": document_type, **classification}
        with conn.cursor() as cur:
            cols = ", ".join(f"{k} = %s" for k in update)
            cur.execute(f"UPDATE ocr_documents SET {cols} WHERE id = %s",
                        (*update.values(), doc_id))
        conn.commit()

    print(f"documents classified: {len(rows)}")
    print("issuer/class changes (from -> to):")
    for (a, b), n in moves.most_common(25):
        print(f"  {n:>5}  {a:<28} -> {b}")
    if dry:
        print("\n(dry run - nothing written)")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
