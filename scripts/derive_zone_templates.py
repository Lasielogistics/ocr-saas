#!/usr/bin/env python3
"""Turn agreement across the corpus scan into zone templates.

The scan placed a box wherever it found a value. One box is an observation; a hundred boxes
landing in the same place on the same form is a template. This promotes the second kind.

A cluster is accepted only when the documents genuinely agree. Spread is measured in page
fractions, so a standard deviation of 0.02 means the boxes sit within 2% of the page of each
other - tight for a printed form, and hopeless for a field that appears in a different place
each time. Anything looser is left alone rather than averaged into a rectangle that points
between two real positions and reads neither.

Templates a person drew are never overwritten. A drawn box is a direct statement about where
the value is; a derived one is an inference from OCR that may be repeating the same mistake
across a thousand documents.

    docker exec tms-ocr-api python /tmp/derive_zone_templates.py --dry-run
    docker exec tms-ocr-api python /tmp/derive_zone_templates.py
"""
import argparse
import sys

sys.path.insert(0, "/app")

from shared.zone_ocr import DEFAULT_TENANT_ID, get_conn  # noqa: E402

# At least this many documents must agree before their agreement means anything.
MIN_SAMPLES = 5
# Maximum spread, in fractions of the page, on either axis.
MAX_SPREAD = 0.030
# Boxes read with less certainty than this are not evidence of anything.
MIN_MEAN_CONFIDENCE = 0.55
# Barely grown, unlike a template built from drawn boxes. A person drags an approximate
# rectangle and clipping a character is fatal, so those are widened generously. These boxes
# come from the OCR engine and already sit tight against the value, so the same generosity
# just swallows the neighbours - at p90 x 1.25 the fenix container zone spanned half the page
# and read "REKKFU7795355A" instead of "KKFU7795355".
GROW = 1.10
PAD = 0.003


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--min-samples", type=int, default=MIN_SAMPLES)
    ap.add_argument("--max-spread", type=float, default=MAX_SPREAD)
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()

    # Median centre and 90th-percentile extent, the same shape of aggregate the drawn-box
    # path uses, so a derived template and a drawn one are built the same way.
    cur.execute("""
        SELECT location, field_name,
               count(*)                                                       AS n,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY x + w/2.0)         AS cx,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY y + h/2.0)         AS cy,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY w)                 AS pw,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY h)                 AS ph,
               stddev_pop(x)                                                  AS sd_x,
               stddev_pop(y)                                                  AS sd_y,
               avg(confidence)                                                AS conf
          FROM ocr_auto_boxes
         WHERE location IS NOT NULL AND location <> 'unknown'
         GROUP BY 1, 2
        HAVING count(*) >= %s
         ORDER BY location, field_name
    """, (args.min_samples,))
    rows = cur.fetchall()

    accepted, rejected = [], []
    for loc, field, n, cx, cy, pw, ph, sd_x, sd_y, conf in rows:
        sd_x, sd_y, conf = float(sd_x or 0), float(sd_y or 0), float(conf or 0)
        if sd_x > args.max_spread or sd_y > args.max_spread:
            rejected.append((loc, field, n, sd_x, sd_y, conf, "boxes disagree"))
            continue
        if conf < MIN_MEAN_CONFIDENCE:
            rejected.append((loc, field, n, sd_x, sd_y, conf, "read too weakly"))
            continue

        w = min(float(pw) * GROW + PAD * 2, 1.0)
        h = min(float(ph) * GROW + PAD * 2, 1.0)
        x = min(max(float(cx) - w / 2, 0.0), 1.0)
        y = min(max(float(cy) - h / 2, 0.0), 1.0)
        w, h = min(w, 1.0 - x), min(h, 1.0 - y)
        accepted.append((loc, field, n, x, y, w, h, sd_x, sd_y, conf))

    print(f"clusters with >= {args.min_samples} documents: {len(rows)}")
    print(f"  accepted : {len(accepted)}")
    print(f"  rejected : {len(rejected)}\n")

    print(f"{'location':<17}{'field':<19}{'n':>5}  {'spread':>13}  {'conf':>5}")
    for loc, field, n, x, y, w, h, sd_x, sd_y, conf in accepted:
        print(f"  {loc:<15}{field:<19}{n:>5}  {sd_x:.3f}/{sd_y:.3f}  {conf:5.2f}")

    if rejected:
        print(f"\nnot promoted:")
        for loc, field, n, sd_x, sd_y, conf, why in rejected[:15]:
            print(f"  {loc:<15}{field:<19}{n:>5}  {sd_x:.3f}/{sd_y:.3f}  {conf:5.2f}  {why}")
        if len(rejected) > 15:
            print(f"  ... and {len(rejected)-15} more")

    if args.dry_run:
        print("\n(dry run - nothing written)")
        conn.close()
        return 0

    written = skipped = 0
    for loc, field, n, x, y, w, h, sd_x, sd_y, conf in accepted:
        # Never displace a human. A drawn box states where the value is; this only infers it.
        cur.execute("""
            INSERT INTO ocr_zone_templates
                   (tenant_id, location, field_name, page_number, x, y, w, h,
                    sample_count, origin)
            VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, 'derived')
            ON CONFLICT (tenant_id, location, field_name, page_number) DO UPDATE
               SET x = EXCLUDED.x, y = EXCLUDED.y, w = EXCLUDED.w, h = EXCLUDED.h,
                   sample_count = EXCLUDED.sample_count, origin = 'derived'
             WHERE ocr_zone_templates.origin = 'derived'
        """, (DEFAULT_TENANT_ID, loc, field, x, y, w, h, n))
        if cur.rowcount:
            written += 1
        else:
            skipped += 1

    conn.commit()
    conn.close()
    print(f"\ntemplates written: {written}   left alone (drawn by a person): {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
