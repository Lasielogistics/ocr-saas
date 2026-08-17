#!/usr/bin/env python3
"""Batch upload pending OCR files to the API."""
import os
import sys
import time
from pathlib import Path

import requests

# Port 3000 was the old UI port; nginx moved to :80 and ocr_api is published on :9010.
# Going straight at ocr_api skips the proxy's body-size limit for large scans.
API_BASE = os.getenv("OCR_API_BASE", "http://localhost:9010/api/v1")
CUSTOMER_ID = "cust_test_001"
API_KEY = "ocr_test_key_123"
PENDING_DIR = Path("/data/ocr/pending")


def upload_file(filepath: Path) -> dict:
    """Upload a single file to the OCR API."""
    with open(filepath, "rb") as f:
        files = {"file": (filepath.name, f)}
        headers = {"X-API-Key": API_KEY}
        response = requests.post(
            f"{API_BASE}/upload",
            files=files,
            headers=headers,
            timeout=60
        )
    return response.json()


def main():
    # Only the drop directory itself, never its subdirectories. pending/{customer_id}/ is
    # the upload endpoint's own storage - the files in there are named by job_id and are
    # already ingested, so uploading from it just re-creates them as new documents.
    files = []
    for ext in ("*.pdf", "*.jpg", "*.jpeg", "*.png", "*.tiff", "*.tif", "*.bmp"):
        files.extend(f for f in PENDING_DIR.glob(ext) if f.is_file())

    files = sorted(set(files))
    total = len(files)

    print(f"Found {total} files to upload")
    print(f"Uploading to {API_BASE}")
    print("-" * 50)

    success = 0
    failed = 0

    for i, filepath in enumerate(files, 1):
        try:
            result = upload_file(filepath)
            if "job_id" in result:
                print(f"[{i}/{total}] OK: {filepath.name} -> job_id={result['job_id']}")
                success += 1
            else:
                print(f"[{i}/{total}] FAIL: {filepath.name} -> {result}")
                failed += 1
        except Exception as e:
            print(f"[{i}/{total}] ERROR: {filepath.name} -> {e}")
            failed += 1

        # Small delay to avoid overwhelming the API
        if i % 10 == 0:
            time.sleep(0.5)

    print("-" * 50)
    print(f"Done: {success} succeeded, {failed} failed")


if __name__ == "__main__":
    main()
