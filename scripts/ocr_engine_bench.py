#!/usr/bin/env python3
"""Compare OCR engines on the two jobs this system actually asks of them.

The existing scripts/ocr_benchmark.py compares raw text and wall time, which says little
about whether a value came out right. These documents provide their own answer key: 467 of
them carry the container number in the filename, and a container number is a checkable shape,
so "did the engine read HAMU4702801" is a fact rather than a judgement.

Two measurements, because zone OCR and page extraction fail differently:

  page   run the engine over the whole page and ask whether the right container number is
         anywhere in the output. This is the recall question - would we find it at all.
  crop   run the engine over just the region the scan located the number in, and ask whether
         it reads exactly right. This is what the review page does when a box is drawn, and
         small crops are where engines diverge most.

Usage, inside the ocr_api container (which has tesseract, and where the engines were
installed):

    docker cp scripts/ocr_engine_bench.py tms-ocr-api:/tmp/
    docker exec tms-ocr-api python /tmp/ocr_engine_bench.py --limit 40
    docker exec tms-ocr-api python /tmp/ocr_engine_bench.py --limit 40 --engines tesseract rapidocr
"""
import argparse
import re
import sys
import time
from collections import defaultdict

sys.path.insert(0, "/app")

from shared.zone_ocr import (  # noqa: E402
    get_conn,
    render_page,
    resolve_document_path,
    upscale_for_ocr,
)

CONTAINER_RE = re.compile(r"[A-Z]{4}\d{7}")

_engines = {}


def _rapidocr():
    if "rapidocr" not in _engines:
        from rapidocr_onnxruntime import RapidOCR
        _engines["rapidocr"] = RapidOCR()
    return _engines["rapidocr"]


def _paddle():
    if "paddleocr" not in _engines:
        from paddleocr import PaddleOCR
        # Angle classification off: these are flatbed scans, not phone photos, and it roughly
        # doubles the time per page for no gain here.
        #
        # oneDNN off because paddlepaddle 3.3.1 cannot run its own models through that
        # backend on this machine - every inference raises
        # "ConvertPirAttribute2RuntimeAttribute not support" out of onednn_instruction.cc.
        # Without it the models run correctly, just without the oneDNN speedups.
        _engines["paddleocr"] = PaddleOCR(lang="en", use_textline_orientation=False,
                                          enable_mkldnn=False)
    return _engines["paddleocr"]


def read_tesseract(img, psm):
    import pytesseract
    return pytesseract.image_to_string(img, config=f"--psm {psm} -l eng")


def read_rapidocr(img, psm):
    import numpy as np
    arr = np.array(img.convert("RGB"))
    # A crop is already a single line of text. Leaving detection on makes the model hunt for
    # text regions inside a strip barely taller than the characters, and it often finds none -
    # so for crops, recognition is asked for directly.
    if psm == 7:
        res, _ = _rapidocr()(arr, use_det=False, use_cls=False, use_rec=True)
        if res:
            return " ".join(r[0] if isinstance(r, (list, tuple)) else str(r) for r in res)
        return ""
    res, _ = _rapidocr()(arr)
    return " ".join(line[1] for line in res) if res else ""


def _paddle_rec():
    """Recognition without detection, for crops.

    Same reason RapidOCR needed it: a crop is already one line, and making the detector hunt
    for text regions inside a strip barely taller than the characters mostly finds nothing.
    Comparing a detect-then-read pipeline against a read-only one would not be a fair test.
    """
    if "paddle_rec" not in _engines:
        from paddleocr import TextRecognition
        _engines["paddle_rec"] = TextRecognition(enable_mkldnn=False)
    return _engines["paddle_rec"]


def read_paddleocr(img, psm):
    import numpy as np
    arr = np.array(img.convert("RGB"))
    if psm == 7:
        out = _paddle_rec().predict(arr)
        texts = []
        for r in out or []:
            if isinstance(r, dict):
                t = r.get("rec_text") or r.get("text")
                if t:
                    texts.append(t)
        return " ".join(texts)
    out = _paddle().predict(arr)
    texts = []
    for page in out or []:
        # paddleocr 3.x returns dict-like results; older builds return nested lists.
        if isinstance(page, dict) and "rec_texts" in page:
            texts.extend(page["rec_texts"])
        else:
            for line in page or []:
                try:
                    texts.append(line[1][0])
                except Exception:
                    pass
    return " ".join(texts)


READERS = {"tesseract": read_tesseract, "rapidocr": read_rapidocr, "paddleocr": read_paddleocr}


def normalize(text):
    """Uppercase and strip separators, so a space inside a container number is not a miss."""
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--engines", nargs="+", default=list(READERS))
    args = ap.parse_args()

    conn = get_conn()
    cur = conn.cursor()
    # Documents whose filename states the container number, and which the scan has already
    # located a box in so the crop test has a region to work with.
    #
    # Ordered by job_id alone, deliberately. An earlier version put boxed documents first,
    # which quietly changed the sample every time the scan wrote another box - two runs of
    # the same command were scoring different documents and were not comparable.
    cur.execute("""
        SELECT d.job_id,
               substring(d.filename from '[A-Z]{4}[0-9]{7}') AS truth,
               b.x, b.y, b.w, b.h
          FROM ocr_documents d
          JOIN ocr_auto_boxes b
            ON b.job_id = d.job_id AND b.field_name = 'container_number'
         WHERE d.filename ~ '[A-Z]{4}[0-9]{7}'
         ORDER BY d.job_id
         LIMIT %s
    """, (args.limit,))
    rows = cur.fetchall()
    conn.close()

    page_hits = defaultdict(int)
    page_time = defaultdict(float)
    crop_hits = defaultdict(int)
    crop_time = defaultdict(float)
    n_page = n_crop = 0

    print(f"documents: {len(rows)}   engines: {', '.join(args.engines)}")
    print("(page = right container number anywhere in the output;"
          " crop = exact read of the located region)\n")

    for job_id, truth, x, y, w, h in rows:
        try:
            img = render_page(resolve_document_path(job_id))
        except Exception as exc:
            print(f"  skip {job_id}: {exc}")
            continue
        n_page += 1
        want = normalize(truth)

        crop = None
        if x is not None:
            W, H = img.width, img.height
            pad = 6
            box = (max(0, int(x * W) - pad), max(0, int(y * H) - pad),
                   min(W, int((x + w) * W) + pad), min(H, int((y + h) * H) + pad))
            if box[2] > box[0] and box[3] > box[1]:
                crop = upscale_for_ocr(img.crop(box))
                n_crop += 1

        for name in args.engines:
            reader = READERS[name]
            t0 = time.time()
            try:
                text = reader(img, 6)
            except Exception as exc:
                print(f"  {name} failed on {job_id}: {str(exc)[:70]}")
                text = ""
            page_time[name] += time.time() - t0
            if want and want in normalize(text):
                page_hits[name] += 1

            if crop is not None:
                t0 = time.time()
                try:
                    ctext = reader(crop, 7)
                except Exception:
                    ctext = ""
                crop_time[name] += time.time() - t0
                if want and want in normalize(ctext):
                    crop_hits[name] += 1

    print(f"{'engine':<12} {'page recall':>16} {'s/page':>8}   {'crop exact':>16} {'s/crop':>8}")
    for name in args.engines:
        pr = f"{page_hits[name]}/{n_page} = {100*page_hits[name]/max(n_page,1):5.1f}%"
        cr = f"{crop_hits[name]}/{n_crop} = {100*crop_hits[name]/max(n_crop,1):5.1f}%"
        print(f"{name:<12} {pr:>16} {page_time[name]/max(n_page,1):7.2f}   "
              f"{cr:>16} {crop_time[name]/max(n_crop,1):7.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
