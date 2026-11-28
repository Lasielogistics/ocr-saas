#!/usr/bin/env python3
"""Watch /data/ocr/pending for dropped scans and upload each one to the OCR API.

pending/ is the inbox: scans are copied into its top level (robocopy from the Windows
Scans share, scanner drops, manual copies). Nothing else picks those files up - a
document is only OCR'd once it goes through POST /api/v1/upload, which creates the job
row and queues the worker. This service is that bridge.

Files are left where they are after upload. Robocopy re-copies anything missing from the
destination, so deleting or moving uploaded files would make every sync re-upload them.
Instead every file that has been dealt with is recorded in a ledger, keyed by content
hash, so a re-copied or renamed duplicate is skipped too.

Subdirectories are never touched: pending/{customer_id}/ is the upload endpoint's own
storage, and its files are already ingested.
"""
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import requests

PENDING_DIR = Path(os.getenv("INBOX_DIR", "/data/pending"))
LEDGER_PATH = Path(os.getenv("LEDGER_PATH", "/state/inbox-ledger.jsonl"))
API_BASE = os.getenv("OCR_API_BASE", "http://ocr_api:9000/api/v1")
API_KEY = os.environ["OCR_INBOX_API_KEY"]
DATABASE_URL = os.environ["DATABASE_URL"]
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "30"))
# A multi-page PDF is split into 200dpi pages inside the upload request, so big ones are slow.
UPLOAD_TIMEOUT = int(os.getenv("UPLOAD_TIMEOUT", "900"))

SUPPORTED = {".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp"}

log = logging.getLogger("inbox")


def file_sig(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Ledger:
    """Append-only record of every inbox file that has been dealt with."""

    def __init__(self, path: Path):
        self.path = path
        self.by_hash: dict[str, dict] = {}
        self.by_sig: set[tuple[str, int, int]] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            for line in path.read_text().splitlines():
                if line.strip():
                    self._index(json.loads(line))

    def _index(self, entry: dict) -> None:
        self.by_hash[entry["sha256"]] = entry
        self.by_sig.add((entry["name"], entry["size"], entry["mtime_ns"]))

    def seen(self, name: str, sig: tuple[int, int]) -> bool:
        return (name, *sig) in self.by_sig

    def record(self, path: Path, sig: tuple[int, int], digest: str, status: str, **extra) -> None:
        entry = {
            "sha256": digest,
            "name": path.name,
            "size": sig[0],
            "mtime_ns": sig[1],
            "status": status,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **extra,
        }
        with open(self.path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        self._index(entry)


def already_in_db(name: str) -> bool:
    """True if this filename was ingested before the ledger existed.

    Single-page uploads keep their filename; multi-page PDFs only exist as their split
    pages, named "{stem}_page_{n}.png".
    """
    with psycopg2.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM ocr_documents WHERE filename = %s OR filename = %s LIMIT 1",
            (name, f"{Path(name).stem}_page_1.png"),
        )
        return cur.fetchone() is not None


def upload(path: Path) -> requests.Response:
    with open(path, "rb") as f:
        return requests.post(
            f"{API_BASE}/upload",
            files={"file": (path.name, f)},
            headers={"X-API-Key": API_KEY},
            timeout=UPLOAD_TIMEOUT,
        )


def candidates() -> list[Path]:
    files = []
    for p in PENDING_DIR.iterdir():
        if p.name.startswith((".", "~$")) or p.suffix.lower() not in SUPPORTED:
            continue
        if p.is_file():
            files.append(p)
    return sorted(files)


def process(path: Path, sig: tuple[int, int], ledger: Ledger) -> None:
    digest = sha256(path)

    prior = ledger.by_hash.get(digest)
    if prior and prior["status"] != "rejected":
        ledger.record(path, sig, digest, "duplicate", of=prior["name"], job_id=prior.get("job_id"))
        log.info("duplicate of %s, skipped: %s", prior["name"], path.name)
        return

    if already_in_db(path.name):
        ledger.record(path, sig, digest, "already_ingested")
        log.info("already ingested, skipped: %s", path.name)
        return

    resp = upload(path)
    if resp.ok:
        body = resp.json()
        ledger.record(
            path, sig, digest, "uploaded",
            job_id=body.get("job_id"),
            parent_job_id=body.get("parent_job_id"),
            page_count=body.get("page_count"),
        )
        log.info("uploaded %s -> job %s (%s page(s))", path.name, body.get("job_id"), body.get("page_count"))
    elif 400 <= resp.status_code < 500 and resp.status_code not in (401, 408, 429):
        # The API refused this file (too large, unsupported, unreadable). Retrying won't
        # help; it gets another try only if the file itself changes.
        ledger.record(path, sig, digest, "rejected", http_status=resp.status_code, detail=resp.text[:500])
        log.warning("rejected %s: HTTP %s %s", path.name, resp.status_code, resp.text[:200])
    else:
        resp.raise_for_status()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ledger = Ledger(LEDGER_PATH)
    log.info("watching %s, ledger has %d entries", PENDING_DIR, len(ledger.by_hash))

    # A file is only picked up once its size and mtime hold still across two polls, so a
    # copy still in progress is never uploaded half-written.
    last_sig: dict[str, tuple[int, int]] = {}

    while True:
        current: dict[str, tuple[int, int]] = {}
        for path in candidates():
            try:
                sig = file_sig(path)
            except FileNotFoundError:
                continue
            current[path.name] = sig
            if ledger.seen(path.name, sig) or last_sig.get(path.name) != sig:
                continue
            try:
                process(path, sig, ledger)
            except Exception as e:
                # API or DB unreachable: leave it unrecorded so the next poll retries.
                log.error("failed %s, will retry: %s", path.name, e)
        last_sig = current
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
